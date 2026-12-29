"""
Censo de corpus e sugestão/geração idempotente de `.atlasignore` (v4.0 / item 2.4.3).

Classifica arquivos por linguagem e tier de resolução, detecta padrões comuns de
ruído com heurísticas lineares O(N) (sem regex propensa a ReDoS) e sugere regras
prontas para `.atlasignore` sem apagar entradas já configuradas pelo usuário.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Set

import click

from codesteer_atlas.config import (
    ATLASIGNORE_FILENAME,
    CENSUS_LARGE_DATA_BYTES,
    CENSUS_MINIFIED_LINE_CHARS,
    CENSUS_SAMPLE_BYTES,
    IGNORE_DIRS,
    IMPORT_RESOLUTION_TIERS,
    MAX_FILE_SIZE,
    SCIP_INDEXERS,
    SUPPORTED_EXTENSIONS,
)
from codesteer_atlas.indexer import load_atlasignore_spec, should_ignore

_NOISE_FIXTURE_DIRS = frozenset(
    {"fixtures", "__snapshots__", "testdata", "mocks", "golden", "cassettes"}
)
_GENERATED_DIRS = frozenset({"generated", "gen"})
_GENERATED_SUFFIXES = (
    ".pb.go",
    "_pb2.py",
    "_pb2_grpc.py",
    ".g.dart",
    ".freezed.dart",
    ".designer.cs",
)
_GENERATED_MARKERS = (
    "// code generated",
    "@generated",
    "auto-generated",
    "do not edit",
)
_MINIFIED_SUFFIXES = (".min.js", ".min.css", ".bundle.js")
_DATA_EXTENSIONS = frozenset({".json", ".xml", ".yaml", ".yml"})


@dataclass
class CensusReport:
    """Relatório estruturado do censo de corpus do workspace."""

    workspace: str
    total_files_scanned: int = 0
    eligible_files: int = 0
    ignored_files: int = 0
    oversized_files: int = 0
    languages: Dict[str, int] = field(default_factory=dict)
    resolution_tiers: Dict[str, int] = field(default_factory=dict)
    noise_findings: Dict[str, List[str]] = field(default_factory=dict)
    suggested_ignore: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "workspace": self.workspace,
            "total_files_scanned": self.total_files_scanned,
            "eligible_files": self.eligible_files,
            "ignored_files": self.ignored_files,
            "oversized_files": self.oversized_files,
            "languages": dict(sorted(self.languages.items())),
            "resolution_tiers": dict(sorted(self.resolution_tiers.items())),
            "noise_findings": {
                key: sorted(values) for key, values in sorted(self.noise_findings.items())
            },
            "suggested_ignore": list(self.suggested_ignore),
        }


def _read_sample_text(file_path: Path, max_bytes: int = CENSUS_SAMPLE_BYTES) -> str:
    """Lê apenas um prefixo limitado do arquivo para inspeção O(1)."""
    try:
        with open(file_path, "rb") as handle:
            raw = handle.read(max_bytes)
        return raw.decode("utf-8", errors="ignore")
    except OSError:
        return ""


def _has_generated_header(sample: str) -> bool:
    lines = sample.splitlines()[:10]
    head = "\n".join(lines).lower()
    return any(marker in head for marker in _GENERATED_MARKERS)


def _looks_minified_content(sample: str) -> bool:
    if not sample:
        return False
    return any(len(line) > CENSUS_MINIFIED_LINE_CHARS for line in sample.splitlines())


def _first_matching_dir_rule(rel_parts: tuple[str, ...], names: frozenset[str]) -> Optional[str]:
    """Retorna o prefixo de diretório (`a/b/`) do primeiro segmento que casa com `names`."""
    dir_parts = rel_parts[:-1]
    for idx, part in enumerate(dir_parts):
        if part.lower() in names:
            return "/".join(dir_parts[: idx + 1]) + "/"
    return None


def analyze_workspace_census(workspace_path: Path) -> CensusReport:
    """
    Executa censo determinístico do workspace e sugere regras para `.atlasignore`.

    Reaproveita `SUPPORTED_EXTENSIONS`, `IMPORT_RESOLUTION_TIERS`, `SCIP_INDEXERS`,
    `IGNORE_DIRS`, `MAX_FILE_SIZE` e `load_atlasignore_spec`/`should_ignore`.
    """
    root = Path(workspace_path).resolve()
    if not root.exists() or not root.is_dir():
        raise ValueError(f"O diretório do workspace '{root}' não existe.")

    atlas_spec = load_atlasignore_spec(root)
    languages: Dict[str, int] = {}
    resolution_tiers: Dict[str, int] = {"treesitter": 0, "none": 0, "scip_capable": 0}
    noise_findings: Dict[str, List[str]] = {
        "fixtures": [],
        "generated": [],
        "minified": [],
        "oversized_or_large_data": [],
    }
    suggestions: Set[str] = set()
    total_scanned = 0
    eligible = 0
    ignored = 0
    oversized = 0

    treesitter_langs = IMPORT_RESOLUTION_TIERS.get("treesitter", frozenset())
    scip_langs = frozenset(SCIP_INDEXERS.keys())

    for current_dir, dir_names, file_names in os.walk(root):
        current_path = Path(current_dir)
        # Mantém a travessia determinística e pula diretórios built-in/ocultos
        kept_dirs: List[str] = []
        for d_name in sorted(dir_names):
            dir_path = current_path / d_name
            if d_name in IGNORE_DIRS or d_name.startswith("."):
                continue
            if should_ignore(dir_path, root, atlas_spec):
                ignored += 1
                continue
            kept_dirs.append(d_name)
        dir_names[:] = kept_dirs

        for f_name in sorted(file_names):
            file_path = current_path / f_name
            total_scanned += 1
            if file_path.is_symlink():
                try:
                    if not file_path.resolve().is_relative_to(root):
                        ignored += 1
                        continue
                except OSError:
                    ignored += 1
                    continue
            if should_ignore(file_path, root, atlas_spec):
                ignored += 1
                continue

            rel_path = file_path.relative_to(root)
            rel_posix = PurePosixPath(rel_path).as_posix()
            rel_parts = rel_path.parts
            lower_name = f_name.lower()
            ext = file_path.suffix.lower()

            try:
                size = file_path.stat().st_size
            except OSError:
                continue

            # Heurísticas de ruído (O(N), sem ReDoS)
            fixture_rule = _first_matching_dir_rule(rel_parts, _NOISE_FIXTURE_DIRS)
            if fixture_rule:
                noise_findings["fixtures"].append(rel_posix)
                suggestions.add(fixture_rule)

            sample: Optional[str] = None
            gen_rule = _first_matching_dir_rule(rel_parts, _GENERATED_DIRS)
            is_generated = bool(gen_rule) or lower_name.endswith(_GENERATED_SUFFIXES) or ".generated." in lower_name
            if not is_generated and ext in SUPPORTED_EXTENSIONS and size <= MAX_FILE_SIZE:
                sample = _read_sample_text(file_path)
                is_generated = _has_generated_header(sample)
            if is_generated:
                noise_findings["generated"].append(rel_posix)
                if gen_rule:
                    suggestions.add(gen_rule)
                elif lower_name.endswith(_GENERATED_SUFFIXES):
                    for suffix in _GENERATED_SUFFIXES:
                        if lower_name.endswith(suffix):
                            suggestions.add(f"*{suffix}")
                            break
                elif ".generated." in lower_name:
                    suggestions.add("*.generated.*")
                else:
                    suggestions.add(rel_posix)

            is_minified = lower_name.endswith(_MINIFIED_SUFFIXES)
            if not is_minified and ext in {".js", ".css"} and size <= MAX_FILE_SIZE:
                if sample is None:
                    sample = _read_sample_text(file_path)
                is_minified = _looks_minified_content(sample)
            if is_minified:
                noise_findings["minified"].append(rel_posix)
                if lower_name.endswith(_MINIFIED_SUFFIXES):
                    for suffix in _MINIFIED_SUFFIXES:
                        if lower_name.endswith(suffix):
                            suggestions.add(f"*{suffix}")
                            break
                else:
                    suggestions.add(rel_posix)

            is_oversized = size > MAX_FILE_SIZE
            is_large_data = ext in _DATA_EXTENSIONS and size > CENSUS_LARGE_DATA_BYTES
            if is_oversized:
                oversized += 1
            if is_oversized or is_large_data:
                noise_findings["oversized_or_large_data"].append(rel_posix)
                suggestions.add(rel_posix)

            language = SUPPORTED_EXTENSIONS.get(ext)
            if language and not is_oversized:
                eligible += 1
                languages[language] = languages.get(language, 0) + 1
                if language in treesitter_langs:
                    resolution_tiers["treesitter"] += 1
                else:
                    resolution_tiers["none"] += 1
                if language in scip_langs:
                    resolution_tiers["scip_capable"] += 1

    return CensusReport(
        workspace=str(root),
        total_files_scanned=total_scanned,
        eligible_files=eligible,
        ignored_files=ignored,
        oversized_files=oversized,
        languages=languages,
        resolution_tiers=resolution_tiers,
        noise_findings=noise_findings,
        suggested_ignore=sorted(suggestions),
    )


def format_ignore_block(rules: List[str]) -> str:
    """Formata um bloco pronto para `.atlasignore`."""
    if not rules:
        return ""
    header = "# Sugestões adicionadas por atlas-census"
    return "\n".join([header, *rules]) + "\n"


def write_atlasignore_suggestions(
    workspace_path: Path,
    suggestions: List[str],
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Acrescenta apenas regras ausentes ao `.atlasignore`, preservando entradas existentes.

    Idempotente: reexecutar com o mesmo conjunto resulta em `added == []`.
    """
    root = Path(workspace_path).resolve()
    target = root / ATLASIGNORE_FILENAME
    if target.is_symlink() and not target.resolve().is_relative_to(root):
        raise ValueError(
            f"O arquivo '{target}' é um symlink apontando para fora do workspace '{root}'."
        )
    existing_lines: List[str] = []
    if target.is_file():
        existing_lines = target.read_text(encoding="utf-8", errors="ignore").splitlines()

    existing_rules = {
        line.strip()
        for line in existing_lines
        if line.strip() and not line.strip().startswith("#")
    }
    to_add = [rule for rule in suggestions if rule not in existing_rules]
    if dry_run or not to_add:
        return {
            "path": str(target),
            "dry_run": dry_run,
            "added": to_add,
            "already_present": len(suggestions) - len(to_add),
        }

    block = format_ignore_block(to_add)
    prefix = ""
    if existing_lines:
        prefix = "\n".join(existing_lines) + "\n\n"
    target.write_text(prefix + block, encoding="utf-8")
    return {
        "path": str(target),
        "dry_run": False,
        "added": to_add,
        "already_present": len(suggestions) - len(to_add),
    }


def _render_human_report(report: CensusReport) -> str:
    lines = [
        f"Workspace: {report.workspace}",
        f"Arquivos varridos: {report.total_files_scanned}",
        f"Arquivos elegíveis: {report.eligible_files}",
        f"Arquivos ignorados: {report.ignored_files}",
        f"Arquivos acima do limite: {report.oversized_files}",
    ]
    if report.languages:
        lines.append("Linguagens:")
        for lang, count in sorted(report.languages.items(), key=lambda item: (-item[1], item[0])):
            lines.append(f"  - {lang}: {count}")
    lines.append(
        "Tiers: "
        f"treesitter={report.resolution_tiers.get('treesitter', 0)}, "
        f"none={report.resolution_tiers.get('none', 0)}, "
        f"scip_capable={report.resolution_tiers.get('scip_capable', 0)}"
    )
    if report.suggested_ignore:
        lines.append(f"Sugestões para {ATLASIGNORE_FILENAME}: {len(report.suggested_ignore)}")
    return "\n".join(lines)


@click.command()
@click.option(
    "--workspace", "-w", default=".", help="Caminho do workspace a inspecionar."
)
@click.option(
    "--json", "as_json", is_flag=True, default=False, help="Emite relatório JSON determinístico em stdout."
)
@click.option(
    "--suggest-ignore",
    is_flag=True,
    default=False,
    help="Imprime o bloco pronto de sugestões para .atlasignore.",
)
@click.option(
    "--write-atlasignore",
    is_flag=True,
    default=False,
    help="Adiciona sugestões ausentes ao .atlasignore de forma idempotente.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Mostra o que seria gravado em .atlasignore sem modificar o disco.",
)
def cli(
    workspace: str,
    as_json: bool,
    suggest_ignore: bool,
    write_atlasignore: bool,
    dry_run: bool,
) -> None:
    """Inspeciona a composição do corpus e sugere regras para `.atlasignore`."""
    workspace_path = Path(workspace).resolve()
    try:
        report = analyze_workspace_census(workspace_path)
    except ValueError as exc:
        click.echo(f"Erro: {exc}", err=True)
        sys.exit(1)

    write_result: Optional[Dict[str, Any]] = None
    if write_atlasignore or dry_run:
        write_result = write_atlasignore_suggestions(
            workspace_path, report.suggested_ignore, dry_run=dry_run
        )

    if as_json:
        payload = report.to_dict()
        if write_result is not None:
            payload["atlasignore_update"] = write_result
        click.echo(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
        return

    if suggest_ignore:
        block = format_ignore_block(report.suggested_ignore)
        if block:
            click.echo(block, nl=False)
        return

    click.echo(_render_human_report(report))
    if write_result is not None:
        action = "Simulação (dry-run)" if write_result["dry_run"] else "Atualização"
        click.echo(
            f"{action} de {ATLASIGNORE_FILENAME}: "
            f"{len(write_result['added'])} regra(s) nova(s), "
            f"{write_result['already_present']} já presente(s)."
        )


if __name__ == "__main__":
    cli()
