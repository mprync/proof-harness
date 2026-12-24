"""Compile Account.kt with kotlinc, or with the compiler inside an installed Gradle."""
from pathlib import Path
import shutil
import subprocess

program = shutil.which("kotlinc")
if program:
    subprocess.run([program, "Account.kt", "-d", "classes"], check=True)
    library = next(Path(program).resolve().parents[1].rglob("kotlin-stdlib.jar"))
else:
    jars = sorted(Path.home().glob(".gradle/wrapper/dists/*/*/*/lib/kotlin-compiler-embeddable-*.jar"))[-1].parent
    library = next(jars.glob("kotlin-stdlib-*.jar"))
    subprocess.run(["java", "-cp", f"{jars}/*", "org.jetbrains.kotlin.cli.jvm.K2JVMCompiler", "-no-stdlib", "-no-reflect",
                    "-cp", library, "Account.kt", "-d", "classes"], check=True)
shutil.copy(library, "stdlib.jar")
