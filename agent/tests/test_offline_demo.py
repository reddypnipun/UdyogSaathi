"""scripts/offline_demo runs end to end with no key and ends with a send_quote approval waiting for the owner.
Added by Nipun's Claude on 2026-12-08: draft_quote failed with "UNIT_NAME is not configured". OWNER: Pallavi."""
import scripts.offline_demo as demo


def test_offline_demo_ends_with_a_pending_quote_approval(monkeypatch, capsys):
    monkeypatch.setenv("UNIT_NAME", "placeholder")  # records the original value, restored after the test
    monkeypatch.delenv("UNIT_NAME")
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "1")
    demo.main()
    out = capsys.readouterr().out
    assert "UNIT_NAME" not in out and "not configured" not in out
    assert "APPROVAL" in out and "[pending]" in out
