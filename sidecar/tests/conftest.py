"""Unit regressions must not install dependencies in a developer's runtime."""
import pytest


@pytest.fixture(autouse=True)
def prevent_unmocked_runtime_install(monkeypatch, tmp_path):
    from local_subtitle_aligner import runtime
    from supeiyin.alignment.runtime import AlignmentRuntimeManager

    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local-appdata'))
    monkeypatch.setenv('SUPEIYIN_ALIGNMENT_RUNTIME_DIR', str(tmp_path / 'alignment-runtime'))

    run_step = runtime._run_install_step
    prepare = AlignmentRuntimeManager.prepare

    def unexpected_install(command, *args, **kwargs):
        if 'install' in command or 'venv' in command:
            raise AssertionError('Unit test attempted a real runtime install; mock the runtime boundary')
        return run_step(command, *args, **kwargs)

    def isolated_prepare(manager, *args, **kwargs):
        if manager.runtime_dir == tmp_path / 'alignment-runtime':
            raise AssertionError('Unit test attempted default runtime preparation; provide a fake alignment runner')
        return prepare(manager, *args, **kwargs)

    monkeypatch.setattr(runtime, '_run_install_step', unexpected_install)
    monkeypatch.setattr(AlignmentRuntimeManager, 'prepare', isolated_prepare)
