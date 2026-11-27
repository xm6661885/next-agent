"""Semantic recall (vector memory) module. Entry point: mount(app, core)."""
from .config import ModuleRecallConfig, RecallConfig, config_file
from .routes import router
from .service import RecallService, format_block, strip_block

__all__ = ['mount', 'ModuleRecallConfig', 'RecallConfig', 'RecallService', 'format_block', 'strip_block']


def mount(app, core):
    config = config_file(core)
    service = RecallService(core, config)
    core.recall = service
    core.modules['recall'] = service
    app.include_router(router(core, service))
    core.background(config.watch)
