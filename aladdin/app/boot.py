"""Render 启动:把评分快照解出来再拉起网站。build 阶段的文件不一定还在。"""
import gzip
import os
import shutil
from pathlib import Path

root = Path(__file__).resolve().parent
os.chdir(root)
db = root / "snapshot.db"
gz = root / "snapshot.db.gz"
if gz.exists() and (not db.exists() or db.stat().st_size < 1000):
    with gzip.open(gz, "rb") as src, db.open("wb") as dst:
        shutil.copyfileobj(src, dst)
os.environ["ALADDIN_DB"] = str(db)
print(f"ALADDIN_DB={db} exists={db.exists()} size={db.stat().st_size if db.exists() else 0}", flush=True)
os.execvp("uvicorn", [
    "uvicorn", "mini_aladdin.web.main:app",
    "--host", "0.0.0.0", "--port", os.environ.get("PORT", "10000"),
])
