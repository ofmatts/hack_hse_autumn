import json
from pathlib import Path
from shutil import copyfile

from Cython.Build import cythonize
from setuptools import Extension, setup
from setuptools.command.build_py import build_py

DOCS = Path(__file__).resolve().parents[2] / "docs"


class BuildTools(build_py):
    def run(self) -> None:
        super().run()
        package = Path(self.build_lib) / "kontur_tools"
        copyfile(DOCS / "contracts/tools.mcp.schema.json", package / "tools.mcp.schema.json")

        # Сервер в demo использует те же источники, что сквозной пример команды.
        flow = json.loads((DOCS / "examples/flow.json").read_text(encoding="utf-8"))
        tools = json.loads((DOCS / "examples/tools.json").read_text(encoding="utf-8"))
        steps = flow["completed"]["steps"]
        demo = {"web.search": {}, "arxiv.search": {}}
        for node in flow["draft"]["nodes"]:
            for call in node["calls"]:
                demo[call["tool"]][call["query"]] = steps[node["id"]]["sources"]
        demo["arxiv.search"][tools["arxiv_call"]["query"]] = [tools["arxiv_source"]]
        for name, node in zip(("first", "second"), flow["draft"]["nodes"][:2], strict=True):
            sources = steps[node["id"]]["sources"]
            demo["web.search"][f"demo {name}"] = sources
            demo["arxiv.search"][f"demo {name}"] = [tools["arxiv_source"]]
        (package / "demo.json").write_text(json.dumps(demo, ensure_ascii=False), encoding="utf-8")


setup(
    cmdclass={"build_py": BuildTools},
    ext_modules=cythonize(
        [Extension("kontur_tools._text", ["kontur_tools/_text.pyx"])],
        build_dir="build/cython",
        compiler_directives={"language_level": 3},
    ),
)
