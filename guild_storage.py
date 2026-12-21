import json
import shutil
import tempfile
from pathlib import Path


def migrate_legacy_data(
    data_dir: Path,
    guild_id: int,
    default_channel_id: int = 0,
    default_role_ids: frozenset[int] = frozenset(),
) -> bool:
    """Copy the single-server data into a guild directory without modifying the source."""
    data_dir = Path(data_dir)
    guilds_dir = data_dir / 'guilds'
    destination = guilds_dir / str(guild_id)
    marker = destination / '.legacy-migrated'
    for existing in guilds_dir.glob('*/.legacy-migrated'):
        if existing.parent.name.isdigit() and existing.parent != destination:
            raise ValueError(
                f"Legacy data was already migrated to Discord server {existing.parent.name}."
            )
    if marker.is_file():
        return False

    files = ('bot_settings.json', 'events.json', 'static_events.json', 'timers.json')
    directories = ('static_images', 'boss_images')
    sources = [data_dir / name for name in (*files, *directories)]
    sources.extend(data_dir.glob('*.png'))
    sources = [source for source in sources if source.exists()]
    if not sources:
        return False
    if destination.exists():
        raise ValueError(f"Cannot migrate legacy data: {destination} already exists.")

    guilds_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f'.{guild_id}-migration-', dir=guilds_dir))
    try:
        for source in sources:
            if source.is_symlink() or (
                source.is_dir() and any(item.is_symlink() for item in source.rglob('*'))
            ):
                raise ValueError(f"Cannot migrate symbolic link in {source}.")
            target = staging / source.name
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)

        for name in ('events.json', 'static_events.json', 'timers.json'):
            path = staging / name
            if not path.exists():
                continue
            with path.open('r', encoding='utf-8') as file:
                entries = json.load(file)
            if not isinstance(entries, list):
                raise ValueError(f"Cannot migrate {path}: expected a list.")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError(f"Cannot migrate {path}: invalid entry.")
                image = entry.get('image')
                if not image:
                    continue
                source_image = Path(str(image).replace('\\', '/')).resolve()
                try:
                    relative_image = source_image.relative_to(data_dir.resolve())
                except ValueError as exc:
                    raise ValueError(f"Cannot migrate image outside {data_dir}: {image}") from exc
                if not relative_image.parts or relative_image.parts[0] == 'guilds':
                    raise ValueError(f"Cannot migrate an image from another server: {image}")
                staged_image = staging / relative_image
                if source_image.is_file() and not staged_image.exists():
                    staged_image.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source_image, staged_image)
                entry['image'] = (destination / relative_image).as_posix()
            with path.open('w', encoding='utf-8') as file:
                json.dump(entries, file, indent=2)

        settings_path = staging / 'bot_settings.json'
        if settings_path.exists():
            with settings_path.open('r', encoding='utf-8') as file:
                settings = json.load(file)
            if not isinstance(settings, dict):
                raise ValueError(f"Cannot migrate {settings_path}: expected an object.")
        else:
            settings = {}
        settings.setdefault('boss_command_channel_id', default_channel_id)
        settings.setdefault('allowed_boss_manager_role_ids', sorted(default_role_ids))
        with settings_path.open('w', encoding='utf-8') as file:
            json.dump(settings, file, indent=2)
        (staging / '.legacy-migrated').write_text('1\n', encoding='utf-8')
        staging.rename(destination)
        return True
    finally:
        if staging.exists():
            shutil.rmtree(staging)
