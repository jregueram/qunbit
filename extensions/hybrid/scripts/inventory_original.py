"""Inventory every original file and Python definition without executing source."""
import ast
from collections import Counter
import hashlib
import json
import io
from pathlib import Path
import shutil
import sys
import tokenize
import tomllib
import zipfile


def build(source_root: Path, archive: Path, project: Path):
    files, definitions, parse_errors, syntax_normalized = [], [], [], []

    def metadata_parse(text, filename):
        try:
            return ast.parse(text, filename=filename)
        except SyntaxError:
            # Python 3.14 PEP 758 permits except A, B:. Normalize ONLY an in-memory
            # parse copy for the 3.12 AST index; never execute or edit the original.
            tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
            lines = text.splitlines(keepends=True)
            offsets, cursor = [], 0
            for line in lines:
                offsets.append(cursor)
                cursor += len(line)
            insertions = []
            for index, token in enumerate(tokens):
                if token.type == tokenize.NAME and token.string == "except":
                    depth, comma, colon, stop = 0, False, None, False
                    for following in tokens[index + 1:]:
                        if following.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
                            break
                        if following.string in ("(", "[", "{"):
                            depth += 1
                        elif following.string in (")", "]", "}"):
                            depth -= 1
                        elif following.string == "," and depth == 0:
                            comma = True
                        elif following.string == ":" and depth == 0:
                            colon = following
                            break
                    if comma and colon:
                        insertions.append((offsets[token.end[0] - 1] + token.end[1], " ("))
                        insertions.append((offsets[colon.start[0] - 1] + colon.start[1], ")"))
            if not insertions:
                raise
            transformed = text
            for offset, insertion in sorted(insertions, reverse=True):
                transformed = transformed[:offset] + insertion + transformed[offset:]
            tree = ast.parse(transformed, filename=filename)
            syntax_normalized.append(filename)
            return tree

    class Definitions(ast.NodeVisitor):
        def __init__(self, path):
            self.path, self.stack = path, []

        def visit_ClassDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_FunctionDef(self, node):
            definitions.append({"file": self.path, "qualified_name": ".".join(self.stack + [node.name]),
                                "line": node.lineno, "signature": ast.unparse(node.args),
                                "docstring": ast.get_docstring(node), "async": isinstance(node, ast.AsyncFunctionDef),
                                "is_test": self.path.startswith("tests/") or Path(self.path).name.startswith("test_"),
                                "preserved": True, "runtime_verified": False})
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

    with zipfile.ZipFile(archive) as original:
        members = [info for info in original.infolist() if not info.is_dir()]
        prefix = "Qunbit/" if all(info.filename.startswith("Qunbit/") for info in members) else ""
        original_files = {info.filename.removeprefix(prefix) if prefix else info.filename: original.read(info) for info in members}
    for relative, content in sorted(original_files.items()):
        path = source_root / relative
        if path.read_bytes() != content:
            raise RuntimeError(f"Original archive and source differ: {relative}")
        files.append({"path": relative, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()})
        if path.suffix in (".py", ".pyw"):
            try:
                tree = metadata_parse(content.decode("utf-8-sig"), relative)
                Definitions(relative).visit(tree)
            except (SyntaxError, UnicodeDecodeError) as exc:
                parse_errors.append({"file": relative, "reason": str(exc)})
    by_subsystem = Counter(item["file"].split("/")[0] for item in definitions if not item["is_test"])
    project_metadata = tomllib.loads((source_root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version_label = archive.stem.removeprefix("Qunbit-codigo-fuente-")
    manifest = {
        "uploaded_filename": archive.name, "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "uploaded_version_label": version_label, "pyproject_version": project_metadata["version"], "requires_python_original": project_metadata["requires-python"], "archive_root_prefix": prefix,
        "files_preserved": len(files), "python_definitions": len(definitions),
        "non_test_python_definitions": sum(not x["is_test"] for x in definitions),
        "python_definition_counts_by_subsystem": dict(sorted(by_subsystem.items())),
        "parse_errors": parse_errors, "metadata_only_pep758_normalized_files": syntax_normalized, "all_file_bytes_match_archive": True,
        "original_code_modified": False, "full_original_application_executed": False,
        "index_scope": "all Python def/async def, including methods/nested/private; JS/Java/assets preserved byte-for-byte, not counted as Python functions",
        "files": files, "definitions": definitions,
    }
    resources = project / "qunbit_extension" / "resources"
    resources.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(archive, resources / "original_qunbit.zip")
    (resources / "original_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # Full API lists are human-readable, with tests reported separately to avoid inflating functional counts.
    lines = ["# Inventario íntegro del Qunbit aportado", "", f"Archivo: `{archive.name}`.", "",
             f"Se preservan **{len(files)} archivos** y **{len(definitions)} definiciones Python**, de las cuales **{manifest['non_test_python_definitions']}** están fuera de archivos de pruebas.", "",
             "Los métodos privados, las funciones anidadas y los auxiliares se incluyen. Una definición no equivale a una estrategia rentable ni a una conexión verificada.", "",
             "Los archivos JavaScript, Java, recursos visuales y configuración también se conservan íntegros dentro del ZIP original; no se cuentan como funciones Python.", "",
             "## Código fuera de pruebas", "", "| Archivo | Función o método | Firma |", "|---|---|---|"]
    for entry in definitions:
        if not entry["is_test"]:
            signature = entry["signature"].replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{entry['file']}` | `{entry['qualified_name']}` | `{signature}` |")
    lines += ["", "## Archivos y huellas", "", "La lista completa con SHA-256 por archivo, definiciones de pruebas y errores de parseo está en `qunbit_extension/resources/original_manifest.json`.", "",
              "## Versiones", "", f"El nombre del ZIP indica {version_label}, mientras que pyproject.toml declara {project_metadata['version']}. Se conserva esa referencia tal como se recibió; no se ha cambiado el versionado de Qunbit.", "", "Para inventariar con Python 3.12 se normalizó exclusivamente en memoria la sintaxis except de PEP 758 en los archivos que la usan. Ningún archivo original se modificó ni se ejecutó para generar este índice."]
    (project / "docs" / "ORIGINAL_FUNCTIONS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {key: value for key, value in manifest.items() if key not in ("files", "definitions")}


if __name__ == "__main__":
    print(json.dumps(build(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])), indent=2))

