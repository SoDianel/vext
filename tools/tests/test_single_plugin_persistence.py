from app import patcher_service, plugin_host


def test_no_single_or_working_persistence_at_shutdown(monkeypatch, tmp_path):
    monkeypatch.setattr(patcher_service, '_root', tmp_path)
    monkeypatch.setattr(patcher_service, '_graph', None)
    monkeypatch.setattr(patcher_service, '_engine', None)
    monkeypatch.setattr(patcher_service, '_mode', 'single')
    monkeypatch.setattr('app.analysis_tap.set_patcher_active', lambda enabled: None)
    assert not hasattr(patcher_service, '_capture_single')
    assert not hasattr(patcher_service, '_capture_working')
    assert not hasattr(patcher_service, 'restore_single')
    assert not hasattr(plugin_host, 'queue_single_restore')
    patcher_service.shutdown()
    assert not (tmp_path / 'single.json').exists()
    assert not (tmp_path / 'working.json').exists()


def test_gain_changes_do_not_write_plugin_settings(monkeypatch, tmp_path):
    class Session:
        host_path = 'test.vst3'
        def command(self, name, **kwargs):
            assert name == 'gain'
    settings_file = tmp_path / 'gains.json'
    monkeypatch.setattr(plugin_host, 'GAINS_FILE', settings_file)
    monkeypatch.setattr(plugin_host, '_open_session', lambda _: Session())
    monkeypatch.setattr(plugin_host, 'state', lambda _: {'ok': True})
    assert plugin_host.set_gain(1, in_db=2) == {'ok': True}
    assert not settings_file.exists()
