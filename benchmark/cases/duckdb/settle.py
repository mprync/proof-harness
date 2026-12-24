"""The night job: add up what the shop sold today, in DuckDB."""
import os
from pathlib import Path
import subprocess

SETTLE = """
INSERT INTO day SELECT sum(amount), count(*) FROM sale WHERE NOT cancelled;
"""
subprocess.run(["sh", Path(__file__).with_name("duckdb.sh"), os.environ["SHOP"]], input=SETTLE, text=True, check=True)
