"""运维与 Docker 脚本 + 配置文件路径回归测试（全部离线）。

覆盖：
  · 所有 shell 脚本 `bash -n` 语法校验；
  · `install-schedule.sh print` / `install-deepen.sh print` 绝不覆盖或删除已安装的 plist，
    且输出可通过 plistlib（及 macOS plutil -lint）校验；
  · `deepen-index.sh` 锁保护、死 PID 锁回收、首轮 `频道 0 个` 提前退出、`--fast` 回退与 >5MB 日志轮转；
  · `start-pansou.sh` / `start-searxng.sh` / `build-pansou.sh` 环回默认绑定、剔除 pioz、
    SearXNG 模板更新保留 secret_key、build-pansou trap + BUILD_OK + regex；
  · `config/*.yaml` 与 `config/searxng/settings.yml` 不含旧 `scripts/start-` / `scripts/build-` 路径；
  · `scripts/deepen-index.sh` 兼容转发 shim 保持完整。
"""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ALL_SCRIPTS = [
    REPO_ROOT / "scripts/deepen-index.sh",
    REPO_ROOT / "scripts/ops/deepen-index.sh",
    REPO_ROOT / "scripts/ops/install-deepen.sh",
    REPO_ROOT / "scripts/ops/install-schedule.sh",
    REPO_ROOT / "scripts/docker/build-pansou.sh",
    REPO_ROOT / "scripts/docker/start-pansou.sh",
    REPO_ROOT / "scripts/docker/start-searxng.sh",
]


@pytest.mark.parametrize("script", ALL_SCRIPTS, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_shell_scripts_pass_bash_syntax_check(script: Path):
    assert script.exists(), f"脚本缺失：{script}"
    assert os.access(script, os.X_OK), f"脚本缺少可执行权限：{script}"
    proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert proc.returncode == 0, f"bash -n 失败 ({script}): {proc.stderr}"


def test_deepen_shim_stays_compatible():
    shim = REPO_ROOT / "scripts/deepen-index.sh"
    text = shim.read_text(encoding="utf-8")
    assert 'exec "$(dirname "$0")/ops/deepen-index.sh" "$@"' in text


@pytest.mark.parametrize(
    "script_rel,label",
    [
        ("scripts/ops/install-schedule.sh", "com.pansearch.maintain"),
        ("scripts/ops/install-deepen.sh", "com.pansearch.deepen"),
    ],
)
def test_install_scripts_print_mode_preserves_existing_plist(tmp_path: Path, script_rel: str, label: str):
    """回归：print 预览模式必须渲染到临时文件，绝不能覆盖或删除已有 $PLIST。"""
    fake_home = tmp_path / "home"
    agents = fake_home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    existing_plist = agents / f"{label}.plist"
    sentinel = "<!-- EXISTING LIVE PLIST MUST NOT BE TOUCHED -->\n"
    existing_plist.write_text(sentinel, encoding="utf-8")

    env = dict(os.environ)
    env["HOME"] = str(fake_home)
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / script_rel), "print"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert existing_plist.exists(), "print 模式绝不能删掉已安装的 plist"
    assert existing_plist.read_text(encoding="utf-8") == sentinel, "print 模式绝不能修改现有 plist"

    parsed = plistlib.loads(proc.stdout.encode("utf-8"))
    assert parsed["Label"] == label
    assert parsed["ProgramArguments"]

    if shutil.which("plutil"):
        rendered = tmp_path / f"{label}.rendered.plist"
        rendered.write_text(proc.stdout, encoding="utf-8")
        lint = subprocess.run(["plutil", "-lint", str(rendered)], capture_output=True, text=True)
        assert lint.returncode == 0, lint.stdout + lint.stderr


def test_deepen_index_early_break_fast_fallback_lock_and_log_rotation(tmp_path: Path):
    """离线端到端验证 deepen-index.sh 的锁、早停、stats --fast 回退与日志轮转。"""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    calls_log = tmp_path / "calls.log"
    fake_bin = tmp_path / "fake-pansearch"
    fake_bin.write_text(
        f"""#!/usr/bin/env bash
echo "$*" >> "{calls_log}"
if [ "$1" = "index" ] && [ "$2" = "crawl" ]; then
  if echo "$*" | grep -q -- "--deepen"; then
    echo "完成：频道 0 个 ｜ 页面 0 ｜ 消息 0 条 ｜ 新增 0 条 ｜ 失败 0 个"
  else
    echo "完成：频道 10 个 ｜ 页面 10 ｜ 消息 200 条 ｜ 新增 5 条 ｜ 失败 0 个"
  fi
  exit 0
fi
if [ "$1" = "index" ] && [ "$2" = "sweep" ]; then
  echo "巡检：热门词 3 个 ｜ 候选 5 ｜ 联网验 5"
  exit 0
fi
if [ "$1" = "index" ] && [ "$2" = "stats" ]; then
  if echo "$*" | grep -q -- "--fast"; then
    # 模拟老 CLI 不认识 --fast，验证自动回退
    echo "No such option: --fast" >&2
    exit 2
  fi
  printf "TG 索引\\n已索引消息 100 条\\n"
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

    # 1. 准备一个 >100 字节日志触发轮转（测试阈值设 100B）+ 死 PID 锁验证自动回收
    log_file = cache_dir / "deepen-launchd.log"
    log_file.write_text("x" * 200, encoding="utf-8")
    dead_lock = cache_dir / "deepen.lock.d"
    dead_lock.mkdir()
    (dead_lock / "pid").write_text("999999\n", encoding="utf-8")

    env = dict(os.environ)
    env.update({
        "PANSEARCH_BIN": str(fake_bin),
        "PANSEARCH_CACHE": str(cache_dir),
        "DEEPEN_LOG": str(log_file),
        "DEEPEN_LOG_MAX_BYTES": "100",
        "ROUNDS": "5",
        "SWEEP_LIMIT": "10",
    })
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/ops/deepen-index.sh")],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert "提前结束" in proc.stdout
    assert not dead_lock.exists(), "脚本退出后必须清理锁目录"
    assert (cache_dir / "deepen-launchd.log.1").exists(), "超过阈值应先备份旧日志"
    assert log_file.stat().st_size == 0, "copy-truncate 后原日志应被截断为 0"

    calls = calls_log.read_text(encoding="utf-8").splitlines()
    deepen_calls = [c for c in calls if "--deepen" in c]
    assert len(deepen_calls) == 1, f"首轮 频道 0 个 后应立刻 break，实际跑了 {len(deepen_calls)} 轮"
    assert any("stats --fast" in c for c in calls)
    assert any(c == "index stats" for c in calls), "--fast 不支持时应自动回退 index stats"

    # 2. 活 PID 锁必须挡住并发重入
    live_lock = cache_dir / "deepen.lock.d"
    live_lock.mkdir()
    (live_lock / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    calls_log.unlink()
    proc2 = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/ops/deepen-index.sh")],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc2.returncode == 0
    assert "跳过" in proc2.stdout
    assert not calls_log.exists(), "被活锁挡住时不应执行任何抓取命令"
    assert live_lock.exists(), "跳过时绝不能误删活进程的锁"


def test_start_searxng_refreshes_template_preserving_secret_and_binds_loopback(tmp_path: Path):
    """离线 stub docker/curl 验证 start-searxng.sh 环回绑定 + 模板变更保密钥 + rotate 换密钥。"""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    docker_args_file = tmp_path / "docker.args"

    docker_stub = stub_dir / "docker"
    docker_stub.write_text(
        f"""#!/usr/bin/env bash
echo "$*" >> "{docker_args_file}"
exit 0
""",
        encoding="utf-8",
    )
    docker_stub.chmod(0o755)

    curl_stub = stub_dir / "curl"
    curl_stub.write_text("#!/usr/bin/env bash\nprintf '200'\n", encoding="utf-8")
    curl_stub.chmod(0o755)

    tpl = tmp_path / "template.yml"
    runtime = tmp_path / "runtime.yml"
    tpl.write_text(
        'server:\n  secret_key: "CHANGEME-generated-by-start-searxng.sh"\n  limiter: false\n',
        encoding="utf-8",
    )

    env = dict(os.environ)
    env.update({
        "PATH": f"{stub_dir}:{env.get('PATH', '')}",
        "SEARXNG_TEMPLATE": str(tpl),
        "SEARXNG_RUNTIME": str(runtime),
        "SEARXNG_READY_TIMEOUT": "1",
    })

    # 1. 首次启动生成随机 secret_key，且默认绑定 127.0.0.1
    p1 = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/docker/start-searxng.sh")],
        capture_output=True,
        text=True,
        env=env,
    )
    assert p1.returncode == 0, p1.stderr
    rt1 = runtime.read_text(encoding="utf-8")
    m1 = re.search(r'secret_key:\s*"([^"]+)"', rt1)
    assert m1 and m1.group(1) != "CHANGEME-generated-by-start-searxng.sh"
    secret1 = m1.group(1)
    docker_log = docker_args_file.read_text(encoding="utf-8")
    assert "-p 127.0.0.1:8889:8080" in docker_log

    # 2. 更新模板并把模板 mtime 设为更新 -> 同步新配置但保留原 secret_key
    tpl.write_text(
        'server:\n  secret_key: "CHANGEME-generated-by-start-searxng.sh"\n  limiter: false\n# updated-flag\n',
        encoding="utf-8",
    )
    future = runtime.stat().st_mtime + 10
    os.utime(tpl, (future, future))

    p2 = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/docker/start-searxng.sh")],
        capture_output=True,
        text=True,
        env=env,
    )
    assert p2.returncode == 0, p2.stderr
    rt2 = runtime.read_text(encoding="utf-8")
    assert "# updated-flag" in rt2
    assert secret1 in rt2, "模板刷新时必须保留既有 secret_key"

    # 3. rotate 必须更换新密钥
    p3 = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/docker/start-searxng.sh"), "rotate"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert p3.returncode == 0, p3.stderr
    rt3 = runtime.read_text(encoding="utf-8")
    m3 = re.search(r'secret_key:\s*"([^"]+)"', rt3)
    assert m3 and m3.group(1) != secret1


def test_docker_scripts_hardening_invariants():
    pansou_start = (REPO_ROOT / "scripts/docker/start-pansou.sh").read_text(encoding="utf-8")
    assert 'BIND="${PANSOU_BIND:-127.0.0.1}"' in pansou_start
    assert '-p "${BIND}:${PORT}:8888"' in pansou_start
    m_plugins = re.search(r'^PLUGINS="([^"]+)"', pansou_start, re.M)
    assert m_plugins is not None
    plugins = [p.strip() for p in m_plugins.group(1).split(",")]
    assert "pioz" not in plugins, "上游半成品插件 pioz 必须从 start-pansou.sh 剔除"
    assert "PANSOU_READY_TIMEOUT" in pansou_start

    pansou_build = (REPO_ROOT / "scripts/docker/build-pansou.sh").read_text(encoding="utf-8")
    assert "trap 'rm -f \"$BUILD_LOG\"' EXIT" in pansou_build
    assert "BUILD_OK=0" in pansou_build and "BUILD_OK=1" in pansou_build
    assert "--platform=\\S+" in pansou_build
    assert "FROM --platform=$BUILDPLATFORM golang:1.24-alpine" not in pansou_build


def test_config_files_have_no_stale_script_paths():
    stale_re = re.compile(r"scripts/(?:start-|build-)")
    for path in list((REPO_ROOT / "config").glob("*.yaml")) + [
        REPO_ROOT / "config/searxng/settings.yml"
    ]:
        text = path.read_text(encoding="utf-8")
        matches = stale_re.findall(text)
        assert not matches, f"{path.relative_to(REPO_ROOT)} 含旧脚本路径：{matches}"
