import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from admin_web import create_admin_app
from guild_storage import migrate_legacy_data
from test_admin_web import DirectController, login


@pytest.fixture
def manager(tmp_path, monkeypatch, boss_module):
    monkeypatch.chdir(tmp_path)
    for name in (
        'ADMIN_WEB_GUILD_ID', 'DISCORD_OAUTH_CLIENT_ID', 'DISCORD_OAUTH_CLIENT_SECRET',
        'DISCORD_OAUTH_REDIRECT_URI',
    ):
        monkeypatch.setenv(name, '')
    monkeypatch.setenv('ADMIN_WEB_OWNER_ID', '42')
    guilds = [
        SimpleNamespace(id=101, name='Alpha', unavailable=False),
        SimpleNamespace(id=202, name='Beta', unavailable=False),
    ]
    bot = SimpleNamespace(
        guilds=guilds,
        get_guild=lambda guild_id: next((guild for guild in guilds if guild.id == guild_id), None),
    )
    return boss_module.BossTimers(bot)


def test_guild_contexts_isolate_settings_timers_and_commands(manager):
    alpha = manager._guild_context(101)
    beta = manager._guild_context(202)
    alpha.admin_web_user_ids = frozenset({43})
    alpha.boss_command_channel_id = 111
    alpha._write_bot_settings(alpha.boss_command_channel_id, frozenset())
    alpha.boss_timers[int(time.time()) + 600] = {'name': 'Alpha only'}
    beta.boss_timers[int(time.time()) + 900] = {'name': 'Beta only'}

    assert alpha.bot_settings_file != beta.bot_settings_file
    assert beta.boss_command_channel_id == 0
    assert asyncio.run(manager.admin_user_has_access('43'))
    assert asyncio.run(manager.admin_list_guilds('43')) == [{'id': '101', 'name': 'Alpha'}]
    assert asyncio.run(manager.admin_guild_context('43', '202')) is None
    assert asyncio.run(manager.admin_guild_context('42', '202')) is beta

    messages = []

    async def defer(**_kwargs):
        pass

    async def send(message, **_kwargs):
        messages.append(message)

    interaction = SimpleNamespace(
        guild_id=101,
        response=SimpleNamespace(defer=defer),
        followup=SimpleNamespace(send=send),
    )
    command = next(command for command in manager.__cog_app_commands__ if command.name == 'boss').get_command('list')
    assert command.binding is manager
    asyncio.run(command.callback(command.binding, interaction))
    assert 'Alpha only' in messages[0]
    assert 'Beta only' not in messages[0]
    choices = asyncio.run(manager._boss_name_autocomplete(interaction, ''))
    assert [choice.value for choice in choices] == ['Alpha only']


def test_dashboard_checks_guild_access_for_every_request(manager):
    alpha = manager._guild_context(101)
    beta = manager._guild_context(202)
    alpha.admin_web_user_ids = frozenset({43})
    beta.admin_web_user_ids = frozenset({44})
    for context in (alpha, beta):
        context.static_image_dir.mkdir(parents=True, exist_ok=True)
        Image.new('RGB', (1, 1)).save(context.static_image_dir / 'image.png')
    manager.admin_authenticate_discord = lambda code: {'id': '43', 'name': 'Alpha admin'}
    app = create_admin_app(
        DirectController(manager), 'client', 'http://localhost/oauth/callback', 'secret'
    )
    app.testing = True
    client = app.test_client()
    token = login(client)

    page = client.get('/')
    assert b'Alpha' in page.data
    assert b'Beta' not in page.data
    assert client.get('/?guild_id=202').status_code == 403
    assert client.get('/api/images', headers={'X-Guild-ID': '101'}).status_code == 200
    assert client.get('/api/images', headers={'X-Guild-ID': '202'}).status_code == 403
    assert client.get('/api/images').status_code == 403
    assert client.delete(
        '/api/images', headers={'X-Guild-ID': '202', 'X-CSRF-Token': token},
        json={'path': (beta.static_image_dir / 'image.png').as_posix()},
    ).status_code == 403
    assert client.put(
        '/api/access-users',
        headers={'X-Guild-ID': '101', 'X-CSRF-Token': token},
        json={'users': [{'id': '44'}]},
    ).status_code == 403

    alpha_image = (alpha.static_image_dir / 'image.png').as_posix()
    beta_image = (beta.static_image_dir / 'image.png').as_posix()
    assert client.get('/images', query_string={'guild_id': '101', 'path': alpha_image}).status_code == 200
    assert client.get('/images', query_string={'guild_id': '101', 'path': beta_image}).status_code == 404
    assert client.get('/images', query_string={'guild_id': '202', 'path': beta_image}).status_code == 403

    with client.session_transaction() as session:
        session['discord_user'] = {'id': '42', 'name': 'Owner'}
    owner_page = client.get('/')
    assert b'Alpha' in owner_page.data and b'Beta' in owner_page.data
    assert client.delete(
        '/api/images', headers={'X-Guild-ID': '101', 'X-CSRF-Token': token},
        json={'path': beta_image},
    ).status_code == 400
    assert (beta.static_image_dir / 'image.png').exists()
    response = client.put(
        '/api/access-users',
        headers={'X-Guild-ID': '202', 'X-CSRF-Token': token},
        json={'users': [{'id': '44', 'name': 'Beta admin'}, {'id': '45', 'name': 'Added'}]},
    )
    assert response.status_code == 200
    assert beta.admin_web_user_ids == frozenset({44, 45})
    assert alpha.admin_web_user_ids == frozenset({43})

    with client.session_transaction() as session:
        session['discord_user'] = {'id': '43', 'name': 'Alpha admin'}
    alpha.admin_web_user_ids = frozenset()
    assert client.get('/api/images', headers={'X-Guild-ID': '101'}).status_code == 403


def test_restore_rejects_another_guild_channel(manager):
    alpha = manager._guild_context(101)
    beta = manager._guild_context(202)
    beta.boss_command_channel_id = 555
    manager.bot.guilds[0].get_channel = lambda channel_id: None
    backup = beta.admin_export_backup()

    with pytest.raises(ValueError, match='Backup-Channel'):
        alpha.admin_import_backup(backup)
    assert alpha.boss_command_channel_id == 0


def test_background_task_never_posts_to_another_guild(manager, capsys):
    alpha = manager._guild_context(101)
    alpha.boss_command_channel_id = 555

    async def ready():
        return None

    manager.bot.wait_until_ready = ready
    manager.bot.get_channel = lambda channel_id: SimpleNamespace(guild=SimpleNamespace(id=202))
    asyncio.run(alpha.manage_boss_timers_task.coro(alpha))

    assert 'does not belong' in capsys.readouterr().out


def test_migration_copies_data_and_rewrites_images(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = Path('data')
    (data / 'static_images').mkdir(parents=True)
    (data / 'static_images' / 'event.png').write_bytes(b'image')
    (data / 'events.json').write_text(
        json.dumps([{'id': 'event', 'image': 'data/static_images/event.png'}]),
        encoding='utf-8',
    )
    (data / 'bot_settings.json').write_text(
        json.dumps({'admin_web_user_ids': [43]}), encoding='utf-8'
    )

    assert migrate_legacy_data(data, 101, 555, frozenset({666}))
    target = data / 'guilds' / '101'
    assert (data / 'events.json').exists()
    assert (target / 'static_images' / 'event.png').read_bytes() == b'image'
    assert json.loads((target / 'events.json').read_text(encoding='utf-8'))[0]['image'] == (
        target / 'static_images' / 'event.png'
    ).as_posix()
    settings = json.loads((target / 'bot_settings.json').read_text(encoding='utf-8'))
    assert settings['admin_web_user_ids'] == [43]
    assert settings['boss_command_channel_id'] == 555
    assert settings['allowed_boss_manager_role_ids'] == [666]
    assert not migrate_legacy_data(data, 101)
    with pytest.raises(ValueError, match='already migrated'):
        migrate_legacy_data(data, 202)
    assert not (data / 'guilds' / '202').exists()


def test_migration_refuses_existing_destination_or_external_image(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = Path('data')
    data.mkdir()
    (data / 'events.json').write_text(
        json.dumps([{'image': str(tmp_path / 'outside.png')}]), encoding='utf-8'
    )
    with pytest.raises(ValueError, match='outside'):
        migrate_legacy_data(data, 101)
    assert not (data / 'guilds' / '101').exists()
    assert (data / 'events.json').exists()

    (data / 'guilds' / '101').mkdir()
    with pytest.raises(ValueError, match='already exists'):
        migrate_legacy_data(data, 101)


def test_migrated_server_keeps_events_and_env_defaults_after_restart(
    tmp_path, monkeypatch, boss_module, capsys
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('ADMIN_WEB_GUILD_ID', '101')
    monkeypatch.setenv('ADMIN_WEB_OWNER_ID', '42')
    for name in ('DISCORD_OAUTH_CLIENT_ID', 'DISCORD_OAUTH_CLIENT_SECRET', 'DISCORD_OAUTH_REDIRECT_URI'):
        monkeypatch.setenv(name, '')
    monkeypatch.setattr(boss_module, 'BOSS_COMMAND_CHANNEL_ID', 555)
    monkeypatch.setattr(boss_module, 'ALLOWED_BOSS_MANAGER_ROLE_IDS', frozenset({666}))
    data = Path('data')
    (data / 'static_images').mkdir(parents=True)
    (data / 'static_images' / 'event.png').write_bytes(b'image')
    (data / 'events.json').write_text(json.dumps([{
        'id': 'event', 'name': 'Legacy event', 'schedule': 'daily', 'time': '20:00',
        'image': 'data/static_images/event.png',
    }]), encoding='utf-8')
    (data / 'bot_settings.json').write_text(
        json.dumps({'admin_web_user_ids': [43]}), encoding='utf-8'
    )
    guild = SimpleNamespace(id=101, name='Alpha', unavailable=False)
    bot = SimpleNamespace(guilds=[guild], get_guild=lambda guild_id: guild if guild_id == 101 else None)

    first = boss_module.BossTimers(bot)._guild_context(101)
    assert first.boss_command_channel_id == 555
    assert first.allowed_boss_manager_role_ids == frozenset({666})
    assert first.admin_web_user_ids == frozenset({43})
    assert first.static_events['event']['image'] == 'data/guilds/101/static_images/event.png'
    assert any(timer['name'] == 'Legacy event' for timer in first.boss_timers.values())

    capsys.readouterr()
    monkeypatch.setenv('ADMIN_WEB_GUILD_ID', '')
    restarted = boss_module.BossTimers(bot)._guild_context(101)
    assert restarted.boss_command_channel_id == 555
    assert restarted.allowed_boss_manager_role_ids == frozenset({666})
    assert restarted.admin_web_user_ids == frozenset({43})
    assert restarted.admin_resolve_image(restarted.static_events['event']['image']) is not None
    assert 'not migrated' not in capsys.readouterr().out


def test_startup_removes_expired_one_time_events_without_deleting_shared_images(manager, capsys):
    root = Path('data') / 'guilds' / '101'
    images = root / 'static_images'
    images.mkdir(parents=True)
    for name in ('temporary.png', 'permanent.png', 'shared.png', 'invalid.png', 'reused.png', 'unknown.png'):
        (images / name).write_bytes(b'image')
    events = [
        {'id': 'expired', 'name': 'Expired', 'date': '2000-01-01', 'time': '00:00',
         'is_one_time': True, 'is_reused_image': False, 'image': (images / 'temporary.png').as_posix()},
        {'id': 'permanent', 'name': 'Permanent', 'date': '2000-01-01', 'time': '00:00',
         'is_one_time': True, 'is_reused_image': True, 'image': (images / 'permanent.png').as_posix()},
        {'id': 'shared', 'name': 'Shared', 'date': '2000-01-01', 'time': '00:00',
         'is_one_time': True, 'is_reused_image': False, 'image': (images / 'shared.png').as_posix()},
        {'id': 'reused', 'name': 'Reused', 'date': '2000-01-01', 'time': '00:00',
         'is_one_time': True, 'is_reused_image': True, 'image': (images / 'reused.png').as_posix()},
        {'id': 'owner', 'name': 'Owner', 'date': '2000-01-01', 'time': '00:00',
         'is_one_time': True, 'is_reused_image': False, 'image': (images / 'reused.png').as_posix()},
        {'id': 'future', 'name': 'Future', 'date': '2099-01-01', 'time': '00:00',
         'is_one_time': True, 'is_reused_image': True, 'image': (images / 'shared.png').as_posix()},
        {'id': 'invalid', 'name': 'Invalid', 'date': 'not-a-date', 'time': '00:00',
         'is_one_time': True, 'is_reused_image': False, 'image': (images / 'invalid.png').as_posix()},
        {'id': 'invalid-zone', 'name': 'Invalid timezone', 'date': '2000-01-01', 'time': '00:00',
         'timezone': 'Not/A_Timezone', 'is_one_time': True, 'is_reused_image': False,
         'image': (images / 'invalid.png').as_posix()},
        {'id': 'unknown', 'name': 'Unknown ownership', 'date': '2000-01-01', 'time': '00:00',
         'is_one_time': True, 'image': (images / 'unknown.png').as_posix()},
    ]
    (root / 'events.json').write_text(json.dumps(events), encoding='utf-8')

    context = manager._guild_context(101)

    assert set(context.static_events) == {'future', 'invalid', 'invalid-zone'}
    assert {event['id'] for event in json.loads((root / 'events.json').read_text(encoding='utf-8'))} == {
        'future', 'invalid', 'invalid-zone'
    }
    assert not (images / 'temporary.png').exists()
    assert all((images / name).exists() for name in (
        'permanent.png', 'shared.png', 'invalid.png', 'reused.png', 'unknown.png'
    ))
    assert 'Invalid' in capsys.readouterr().out


def test_expired_event_is_cleaned_even_without_a_configured_channel(manager):
    context = manager._guild_context(101)
    context.static_image_dir.mkdir(parents=True)
    image = context.static_image_dir / 'temporary.png'
    image.write_bytes(b'image')
    context.static_events['expired'] = {
        'id': 'expired', 'name': 'Expired', 'date': '2000-01-01', 'time': '00:00',
        'is_one_time': True, 'is_reused_image': False, 'image': image.as_posix(),
    }

    async def ready():
        return None

    manager.bot.wait_until_ready = ready
    asyncio.run(context.manage_boss_timers_task.coro(context))

    assert 'expired' not in context.static_events
    assert not image.exists()


def test_expiry_preserves_shared_images_and_rescheduled_one_time_events(manager):
    context = manager._guild_context(101)
    context.data_dir.mkdir(parents=True)
    shared = context.data_dir / 'legacy.png'
    temporary = context.data_dir / 'temporary.png'
    shared.write_bytes(b'image')
    temporary.write_bytes(b'image')
    now = int(time.time())
    context.static_events = {
        'expired': {
            'id': 'expired', 'name': 'Expired', 'date': '2000-01-01', 'time': '00:00',
            'is_one_time': True, 'is_reused_image': False, 'image': shared.as_posix(),
        },
        'rescheduled': {
            'id': 'rescheduled', 'name': 'Rescheduled', 'date': '2000-01-01', 'time': '00:00',
            'is_one_time': True, 'is_reused_image': False, 'image': temporary.as_posix(),
        },
    }
    context.boss_timers = {
        now - 60: {'name': 'Expired', 'static_id': 'expired', 'image': shared.as_posix()},
        now + 600: {'name': 'Rescheduled', 'static_id': 'rescheduled', 'image': temporary.as_posix()},
        now + 900: {'name': 'Other timer', 'image': shared.as_posix(), 'is_custom_image': True},
    }

    asyncio.run(context._cleanup_expired_timers())
    assert 'expired' not in context.static_events
    assert 'rescheduled' in context.static_events
    assert shared.exists() and temporary.exists()

    context.boss_timers.pop(now + 600)
    asyncio.run(context._cleanup_expired_timers())
    assert 'rescheduled' not in context.static_events
    assert not temporary.exists()
    assert shared.exists()


def test_expiring_events_keep_a_reused_image_regardless_of_timer_order(manager):
    context = manager._guild_context(101)
    context.static_image_dir.mkdir(parents=True)
    image = context.static_image_dir / 'reused.png'
    image.write_bytes(b'image')
    for event_id, reused in (('reused', True), ('owner', False)):
        context.static_events[event_id] = {
            'id': event_id, 'name': event_id, 'date': '2000-01-01', 'time': '00:00',
            'is_one_time': True, 'is_reused_image': reused, 'image': image.as_posix(),
        }
    now = int(time.time())
    context.boss_timers = {
        now - 60: {'name': 'reused', 'static_id': 'reused', 'image': image.as_posix()},
        now - 30: {'name': 'owner', 'static_id': 'owner', 'image': image.as_posix()},
    }

    asyncio.run(context._cleanup_expired_timers())
    assert context.static_events == {}
    assert image.exists()
