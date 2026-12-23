from unittest.mock import patch, MagicMock
from scripts import tablet_delivery as delivery
from scripts import specialized_maintenance as maintenance

def signed_fixture(tmp_path):
    p = tmp_path / 'data/qunbit-v02/verified-android-release.json'
    p.parent.mkdir(parents=True)
    p.write_text('{}', encoding='utf-8')
    return tmp_path

def test_completed_signed_release_never_enters_recovery(tmp_path):
    root = signed_fixture(tmp_path)
    with patch.object(delivery, 'pending', return_value=False), patch.object(maintenance, 'specialized_operation') as gate:
        gate.return_value.__enter__.return_value.acquired = False
        assert delivery.resume(root) is None
        gate.assert_not_called()

def test_pending_cleared_before_admission_never_republishes(tmp_path):
    root = signed_fixture(tmp_path)
    with patch.object(delivery, 'pending', side_effect=[True, False]), patch.object(maintenance, 'specialized_operation') as gate, patch.object(delivery, 'retry') as retry:
        gate.return_value.__enter__.return_value.acquired = True
        assert delivery.resume(root) is None
        retry.assert_not_called()

def test_genuinely_pending_still_respects_gate(tmp_path):
    root = signed_fixture(tmp_path)
    with patch.object(delivery, 'pending', return_value=True), patch.object(maintenance, 'specialized_operation') as gate:
        gate.return_value.__enter__.return_value.acquired = False
        gate.return_value.__enter__.return_value.reason = 'another_run_active'
        assert delivery.resume(root) == {'deferred': 'another_run_active'}
        gate.assert_called_once()
