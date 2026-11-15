"""Group chats of Claude agents, More Agents and Chat assistants, on the web and in Telegram / Feishu groups."""
def mount(app, core):
    from .routes import router
    from .service import GroupService
    service = GroupService(core)
    core.modules['groupchat'] = service
    app.include_router(router(core, service))
    service.config.on_change(service.config_changed)
    core.on_startup(service.startup)
    core.background(service.config.watch)
    core.on_shutdown(service.shutdown)
