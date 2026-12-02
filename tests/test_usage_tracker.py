"""Учёт токенов на free-tier: нулевая стоимость и квота запросов."""
import config
import usage_tracker as ut


def _fresh(tmp_path):
    config.USAGE_DB_PATH = str(tmp_path / "usage.db")
    ut.init_db()


def test_cost_is_zero_without_pricing(tmp_path, monkeypatch):
    """Пустой PRICING (NVIDIA free-tier) → стоимость вызова 0."""
    monkeypatch.setattr(config, "PRICING", {})
    monkeypatch.setattr(ut, "PRICING", {})
    assert ut._cost_usd("nvidia/nemotron-3.5-super-vl-120b-a12b", 1000, 500) == 0.0


def test_record_and_report_show_quota(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "NVIDIA_DAILY_REQUEST_QUOTA", 10000)
    monkeypatch.setattr(ut, "NVIDIA_DAILY_REQUEST_QUOTA", 10000)
    _fresh(tmp_path)
    ut.record("nvidia/nemotron-3.5-super-vl-120b-a12b", "capture", "привет", "ответ")
    report = ut.format_usage_report()
    assert "free tier" in report
    assert "Квота запросов" in report and "10 000" in report
    assert "$" not in report          # на бесплатном тире не показываем деньги