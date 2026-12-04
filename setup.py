"""Build the Web UI as part of the kb-cli wheel."""

import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildPy(build_py):
    def run(self):
        super().run()
        if self.editable_mode:
            return

        npm = shutil.which("npm")
        if npm is None:
            raise RuntimeError("Building the kb-cli wheel requires Node.js and npm.")

        source_dir = Path(__file__).resolve().parent / "web"
        static_dir = Path(self.build_lib).resolve() / "kb_cli" / "web" / "static"
        with TemporaryDirectory(prefix="kb-cli-web-") as temp_dir:
            build_dir = Path(temp_dir)
            for name in ("index.html", "package.json", "package-lock.json", "tsconfig.json", "vite.config.ts"):
                shutil.copyfile(source_dir / name, build_dir / name)
            shutil.copytree(source_dir / "src", build_dir / "src")

            subprocess.run([npm, "ci", "--include=dev", "--no-audit", "--no-fund"], cwd=build_dir, check=True)
            subprocess.run([npm, "run", "build", "--", "--outDir", str(static_dir)], cwd=build_dir, check=True)


setup(cmdclass={"build_py": BuildPy})
