"""Message channels (Telegram, ...) bound to Claude agent sessions."""
def mount(app, core):
    from .routes import router
    from .service import ChannelService
    service = ChannelService(core)
    core.modules['channels'] = service
    app.include_router(router(core, service))
    service.config.on_change(service.config_changed)
    core.on_startup(service.startup)
    core.background(service.config.watch)
    core.on_shutdown(service.shutdown)
