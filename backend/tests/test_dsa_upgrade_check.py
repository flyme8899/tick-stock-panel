"""Wave 1 PR-3 (P5): scripts/dsa_upgrade_check.py --doctor 离线脱敏与 7+25 补丁基线单测。"""
from __future__ import annotations

import importlib.util
import json
import shutil
import socket
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "dsa_upgrade_check.py"
_BASELINE = _ROOT / "docs" / "dsa-vendor-patch-baseline.json"
_VENDOR = "vendor/daily_stock_analysis"


@contextmanager
def _load_script() -> Iterator[object]:
    spec = importlib.util.spec_from_file_location("tsp_dsa_upgrade_check_doctor_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


def _clone_doctor_tree(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    shutil.copytree(_ROOT / "backend/app/custom/dsa", root / "backend/app/custom/dsa")
    for rel in (
        "docs/dsa-integration.md",
        "docs/dsa-upgrade.md",
        "docs/dsa-vendor-patch-baseline.json",
        "THIRD_PARTY_NOTICES.md",
        "docker-compose.yml",
    ):
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_ROOT / rel, dst)

    shutil.copytree(
        _ROOT / _VENDOR,
        root / _VENDOR,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".pytest_cache"),
    )
    return root


def test_real_repo_passes_doctor_offline_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_network(*_args, **_kwargs):
        raise AssertionError("offline --doctor must never open a network socket")

    monkeypatch.setattr(socket, "create_connection", _no_network)
    monkeypatch.setattr(socket, "socket", _no_network)

    with _load_script() as mod:
        result = mod.doctor(_ROOT, env={"DSA_BASE_URL": "http://127.0.0.1:8000"})

    assert result["ok"] is True, result["errors"]
    assert result["offline"] is True
    assert result["redacted"] is True
    assert result["checks"]["templates_contract"]["ok"] is True
    assert len(result["checks"]["templates_contract"]["present"]) == 4
    base = result["checks"]["vendor_patch_baseline"]
    assert base["ok"] is True
    assert base["unique_ok"] == 7
    assert base["expected_unique"] == 7
    assert base["modified_ok"] == 25
    assert base["expected_modified"] == 25
    assert base["unmodified_ok"] == 459
    assert base["expected_unmodified"] == 459
    assert base["expected_total"] == 491
    assert base["unexpected_files"] == []
    assert base["invalid_hashes"] == []


def test_doctor_never_echoes_secrets_or_webhook_tokens(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _clone_doctor_tree(tmp_path)
    secrets = {
        "OPENAI_API_KEY": "sk-proj-SUPER_SECRET_OPENAI_VALUE_9999",
        "NEWS_DSA_FEED_TOKEN": "feed-token-DO_NOT_LEAK_777",
        "DSA_REVIEW_DINGTALK_WEBHOOK_URL": "https://oapi.dingtalk.com/robot/send?access_token=DING_SECRET_888",
        "DINGTALK_SECRET": "SEC_ULTRA_PRIVATE_SIGN_666",
        "DSA_BASE_URL": "http://admin:superpass555@127.0.0.1:8000/api?token=QUERY_LEAK_444",
    }
    dotenv_lines = [f"{k}={v}" for k, v in secrets.items()]
    (root / ".env").write_text("\n".join(dotenv_lines) + "\n", encoding="utf-8")

    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("net")))

    with _load_script() as mod:
        rc_human = mod.main(["--doctor", "--root", str(root)])
        human_out = capsys.readouterr().out
        rc_json = mod.main(["--doctor", "--json", "--root", str(root)])
        json_out = capsys.readouterr().out

    assert rc_human == 0
    assert rc_json == 0
    parsed = json.loads(json_out)
    assert parsed["ok"] is True
    cfg = parsed["checks"]["directories_and_config"]["config_status"]
    assert cfg["OPENAI_API_KEY"].startswith("configured(redacted")
    assert cfg["NEWS_DSA_FEED_TOKEN"].startswith("configured(redacted")
    assert cfg["DSA_REVIEW_DINGTALK_WEBHOOK_URL"].startswith("configured(redacted")
    assert cfg["DSA_BASE_URL"] == "http://127.0.0.1:8000"

    forbidden_substrings = (
        "SUPER_SECRET_OPENAI_VALUE_9999",
        "DO_NOT_LEAK_777",
        "DING_SECRET_888",
        "SEC_ULTRA_PRIVATE_SIGN_666",
        "superpass555",
        "QUERY_LEAK_444",
    )
    for secret_fragment in forbidden_substrings:
        assert secret_fragment not in human_out
        assert secret_fragment not in json_out


def test_vendor_baseline_detects_modified_drift_and_missing_unique(tmp_path: Path) -> None:
    root = _clone_doctor_tree(tmp_path)

    patched_file = root / _VENDOR / "src/core/etf_rotation.py"
    patched_file.write_text(patched_file.read_text(encoding="utf-8") + "\n# accidental drift\n", encoding="utf-8")

    unique_file = root / _VENDOR / "src/services/market_review_push.py"
    unique_file.unlink()

    with _load_script() as mod:
        base = mod.check_vendor_baseline(root)
        rc_base = mod.main(["--baseline", "--root", str(root)])
        rc_doc = mod.main(["--doctor", "--root", str(root)])

    assert base["ok"] is False
    assert "src/core/etf_rotation.py" in base["drifted_modified"]
    assert "src/services/market_review_push.py" in base["missing_unique"]
    assert rc_base == 1
    assert rc_doc == 1


def test_vendor_baseline_detects_extra_file_unmodified_drift_and_empty_hash(tmp_path: Path) -> None:
    root = _clone_doctor_tree(tmp_path)

    # 1) 清单外意外新增文件
    extra = root / _VENDOR / "src/unregistered_extra.py"
    extra.write_text("# rogue file\n", encoding="utf-8")

    # 2) 篡改未修改上游文件（459 个之一）
    unmodified = root / _VENDOR / "LICENSE"
    unmodified.write_text(unmodified.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")

    with _load_script() as mod:
        base = mod.check_vendor_baseline(root)
        rc = mod.main(["--baseline", "--root", str(root)])

    assert base["ok"] is False
    assert "src/unregistered_extra.py" in base["unexpected_files"]
    assert "LICENSE" in base["drifted_unmodified"]
    assert rc == 1

    # 3) 基线条目 sha256_lf 为空或非法格式直接判 FAIL，禁止静默跳过
    bad_baseline = root / "docs/dsa-vendor-patch-baseline.json"
    data = json.loads(bad_baseline.read_text(encoding="utf-8"))
    data["unique_files"][0]["sha256_lf"] = ""
    data["modified_files"][0]["sha256_lf"] = "not-a-valid-sha256"
    bad_baseline.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    with _load_script() as mod:
        bad = mod.check_vendor_baseline(root)
    assert bad["ok"] is False
    assert data["unique_files"][0]["path"] in bad["invalid_hashes"]
    assert data["modified_files"][0]["path"] in bad["invalid_hashes"]


def test_templates_contract_detects_missing_template_and_dockerfile_copy(tmp_path: Path) -> None:
    root = _clone_doctor_tree(tmp_path)
    (root / _VENDOR / "templates/report_markdown.j2").unlink()
    dockerfile = root / _VENDOR / "Dockerfile.tsp"
    dockerfile.write_text(
        dockerfile.read_text(encoding="utf-8").replace("COPY . .", "COPY src/ ./src/"),
        encoding="utf-8",
    )

    with _load_script() as mod:
        tpl = mod.check_templates(root)
        rc = mod.main(["--doctor", "--root", str(root)])

    assert tpl["ok"] is False
    assert "templates/report_markdown.j2" in tpl["missing"]
    assert tpl["dockerfile_copies_templates"] is False
    assert rc == 1


def test_check_mode_remains_backward_compatible_on_real_repo(capsys: pytest.CaptureFixture[str]) -> None:
    with _load_script() as mod:
        rc = mod.main(["--check", "--root", str(_ROOT)])
        out = capsys.readouterr().out
    assert rc == 0
    assert out.startswith("OK 四处钉一致")
