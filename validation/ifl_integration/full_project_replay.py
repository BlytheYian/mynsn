"""Replay real bug behaviour against untouched full-project worktrees."""
import hashlib
import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "external" / "full_runs"
OUT = HERE / "artifacts" / "full_projects"

CASES = [
    dict(
        id="tornado-9",
        source="tornado/httputil.py",
        fixed_commit="86cc31f52992fb9d11f92de6fd5496842fea2265",
        buggy_commit="c9d2a3fa573987629ad576e991c2f3b65f4daab4",
        environment_shim="collections.MutableMapping -> collections.abc.MutableMapping",
        direct_ifl_status="blocked: None, string, and mapping inputs are outside the current bounded int/bool interface",
        program="""import collections, collections.abc
collections.MutableMapping = collections.abc.MutableMapping
from tornado.httputil import url_concat
assert url_concat('http://example.com/foo?a=b', None) == 'http://example.com/foo?a=b'
"""),
    dict(
        id="tornado-14",
        source="tornado/ioloop.py",
        fixed_commit="1d02ed606f1c52636462633d009bdcbaac644331",
        buggy_commit="81ee310adcd905fbdf7c98d9fb6ef0c5a46026c2",
        environment_shim="none",
        direct_ifl_status="blocked: constructor state and a class method are outside the current target-function interface",
        program="""from tornado.ioloop import IOLoop
IOLoop.clear_current()
loop = IOLoop(make_current=True)
assert loop is IOLoop.current()
try:
    IOLoop(make_current=True)
except RuntimeError:
    pass
else:
    raise AssertionError('second make_current=True did not raise RuntimeError')
assert loop is IOLoop.current()
loop.close()
"""),
    dict(
        id="tqdm-1",
        source="tqdm/contrib/__init__.py",
        fixed_commit="c0dcf39b046d1b4ff6de14ac99ad9a1b10487512",
        buggy_commit="8cc777fe8401a05d07f2c97e65d15e4460feab88",
        environment_shim="none",
        direct_ifl_status="blocked: iterable and custom progress-class inputs are outside the current bounded int/bool interface",
        program="""from tqdm.contrib import tenumerate
Progress = type('Progress', (), {
    '__init__': lambda self, iterable, **kwargs: setattr(self, 'iterable', iterable),
    '__iter__': lambda self: iter(self.iterable),
})
assert list(tenumerate(['a', 'b'], start=5, tqdm_class=Progress)) == [(5, 'a'), (6, 'b')]
"""),
    dict(
        id="pysnooper-3",
        source="pysnooper/pysnooper.py",
        fixed_commit="15555ed760000b049aff8fecc79d29339c1224c3",
        buggy_commit="6e3d797be3fa0a746fb5b1b7c7fea78eb926c208",
        environment_shim="decorator, future, six, python_toolbox in validation venv",
        direct_ifl_status="blocked: file-path input and filesystem output are outside the current pure target-function interface",
        program="""import pathlib
import tempfile
from pysnooper.pysnooper import get_write_function
path = pathlib.Path(tempfile.gettempdir()) / 'ifl-pysnooper-replay.txt'
path.unlink(missing_ok=True)
get_write_function(str(path))('ok')
assert path.read_text() == 'ok'
path.unlink()
"""),
]


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(case, version):
    worktree = ROOT / f"{case['id']}-{version}"
    source = worktree / case["source"]
    process = subprocess.run([sys.executable, "-B", "-c", case["program"]], cwd=worktree,
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree, check=True,
                            capture_output=True, text=True).stdout.strip()
    expected = case[f"{version}_commit"]
    return dict(version=version, worktree=str(worktree.relative_to(HERE.parent)), commit=commit,
                expected_commit=expected, source_sha256=sha256(source), exit_code=process.returncode,
                stdout=process.stdout, stderr=process.stderr, passed=process.returncode == 0,
                commit_matches=commit == expected)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    results = []
    for case in CASES:
        fixed, buggy = run(case, "fixed"), run(case, "buggy")
        results.append(dict(id=case["id"], source=case["source"],
                            environment_shim=case["environment_shim"], direct_ifl_status=case["direct_ifl_status"],
                            fixed=fixed, buggy=buggy,
                            discriminates=fixed["passed"] and not buggy["passed"] and
                            fixed["commit_matches"] and buggy["commit_matches"]))
    dependencies = {name: importlib.metadata.version(name) for name in
                    ("decorator", "future", "six", "python_toolbox")}
    report = dict(python=sys.version, runtime_dependencies=dependencies, cases=results,
                  discriminating=sum(item["discriminates"] for item in results), total=len(results))
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = ["# 完整專案回歸重播", "",
             "每個案例直接在 BugsInPy 指定 commit 的完整專案原始碼上執行。",
             "通過標準為 fixed 版通過、buggy 版失敗，且 commit 與 metadata 相符。",
             "PySnooper 執行環境依賴：" + ", ".join(f"{k}={v}" for k, v in dependencies.items()), "",
             "| Case | Fixed | Buggy | 可區分 | 環境調整 |", "| --- | --- | --- | --- | --- |"]
    for item in results:
        lines.append(f"| {item['id']} | {'pass' if item['fixed']['passed'] else 'fail'} | "
                     f"{'pass' if item['buggy']['passed'] else 'fail'} | "
                     f"{'yes' if item['discriminates'] else 'no'} | {item['environment_shim']} |")
    lines += ["", "## 與目前 IFL 的直接整合", "",
              "| Case | 直接使用現有 IFL 生成器 | 原因 |", "| --- | --- | --- |"]
    for item in results:
        lines.append(f"| {item['id']} | no | {item['direct_ifl_status'].replace('blocked: ', '')} |")
    lines += ["", "此報告驗證 BugsInPy 的完整原始碼版本及修補行為。現有 IFL 尚未直接對這些完整 API 生成測試；要達成此目標，需先實作具型別契約、module/class adapter、狀態重設與 I/O Oracle 的產品能力。"]
    (OUT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert report["discriminating"] == report["total"], report
    print(json.dumps(dict(discriminating=report["discriminating"], total=report["total"])))


if __name__ == "__main__":
    main()
