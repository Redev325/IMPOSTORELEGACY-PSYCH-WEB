#!/usr/bin/env python3
"""Embed the Impostor Legacy mod folder into Psych Engine's HTML5 asset libraries.

Psych Engine's normal desktop mod filesystem and LuaJIT path are unavailable on
the JavaScript target. This first pass embeds the complete data/assets tree so
the HTML5 build can load them as compiled Lime assets. Lua/video parity is
reported explicitly; it is not silently claimed.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath

SHARED_DIRS = (
    "characters", "data", "images", "custom_events", "custom_notetypes",
    "impostor", "stages", "weeks", "shaders", "scripts", "sounds", "music",
)
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".avi", ".mkv", ".m4v", ".ogv"}


def safe_extract(archive: Path, destination: Path) -> None:
    base = destination.resolve()
    with zipfile.ZipFile(archive) as zf:
        for item in zf.infolist():
            raw_name = item.filename.replace("\\\\", "/")
            if raw_name.startswith("/"):
                raise RuntimeError(f"Unsafe absolute ZIP path: {raw_name}")
            target = (destination / raw_name).resolve()
            if base not in target.parents and target != base:
                raise RuntimeError(f"Unsafe ZIP path traversal: {raw_name}")
        zf.extractall(destination)


def find_mod_root(root: Path) -> Path:
    candidates = [root]
    candidates.extend(p for p in root.iterdir() if p.is_dir())
    for candidate in candidates:
        if (candidate / "characters").is_dir() and (candidate / "weeks").is_dir():
            return candidate
    raise FileNotFoundError("Could not locate a mod folder containing characters/ and weeks/.")


def overlay(source: Path, destination: Path) -> int:
    if not source.is_dir():
        return 0
    count = 0
    for item in source.rglob("*"):
        if not item.is_file():
            continue
        relative = item.relative_to(source)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
        count += 1
    return count


def patch_browser_engine(engine: Path) -> None:
    project_file = engine / "Project.xml"
    project = project_file.read_text(encoding="utf-8")

    # This upstream Psych Engine revision imports desktop Discord/C++ APIs.
    project, discord_count = re.subn(
        r'<define name="DISCORD_ALLOWED"\s*/>',
        '<define name="DISCORD_ALLOWED" if="desktop" />',
        project,
        count=1,
    )
    if discord_count != 1:
        raise RuntimeError("Could not find the upstream DISCORD_ALLOWED define.")

    # Keep the HTML5 song library out of the initial page preload. LoadingState
    # will fetch only the selected song's instrumental/vocals when gameplay starts.
    if '<define name="NO_PRELOAD_ALL" if="html5" />' not in project:
        project, define_count = re.subn(
            r'(<define name="DISCORD_ALLOWED" if="desktop"\s*/>)',
            r'\1\n\t<define name="NO_PRELOAD_ALL" if="html5" />',
            project,
            count=1,
        )
        if define_count != 1:
            raise RuntimeError("Could not add the HTML5 NO_PRELOAD_ALL define.")

    project, songs_preload_count = re.subn(
        r'<library name="songs"\s+preload="true"\s*/>',
        '<library name="songs" preload="false" />',
        project,
        count=1,
    )
    if songs_preload_count != 1 and '<library name="songs" preload="false" />' not in project:
        raise RuntimeError("Could not disable automatic preload of the songs library.")

    # Embed OGG audio in Lime's HTML5 asset libraries. The game distribution
    # ships OGG rather than browser-specific MP3 files.
    project, shared_count = re.subn(
        r'(<assets path="assets/shared"[^>]*?)\s+exclude="\*\.ogg"(\s+if="web"\s*/>)',
        r'\1\2',
        project,
        count=1,
    )
    project, songs_count = re.subn(
        r'(<assets path="assets/songs"[^>]*?)\s+exclude="\*\.ogg"(\s+if="web"\s*/>)',
        r'\1\2',
        project,
        count=1,
    )
    if shared_count != 1 or songs_count != 1:
        raise RuntimeError("Could not enable OGG files in the shared and songs HTML5 libraries.")
    project_file.write_text(project, encoding="utf-8")

    # Psych Engine already has an HTML5 loading state that fetches only the
    # selected song. Its getNextState() gate was commented out upstream; enable
    # it only for this browser build so the preload=false songs library is safe.
    loading_file = engine / "source/states/LoadingState.hx"
    loading_source = loading_file.read_text(encoding="utf-8")
    disabled_gate = """\t\t/*#if NO_PRELOAD_ALL
\t\tvar loaded:Bool = false;
\t\tif (PlayState.SONG != null) {
\t\t\tloaded = isSoundLoaded(getSongPath()) && (!PlayState.SONG.needsVoices || isSoundLoaded(getVocalPath())) && isLibraryLoaded('week_assets');
\t\t}
\t\t
\t\tif (!loaded)
\t\t\treturn new LoadingState(target, stopMusic, directory);
\t\t#end*/"""
    enabled_gate = """\t\t#if NO_PRELOAD_ALL
\t\tvar loaded:Bool = false;
\t\tif (PlayState.SONG != null) {
\t\t\tloaded = isSoundLoaded(getSongPath()) && (!PlayState.SONG.needsVoices || isSoundLoaded(getVocalPath())) && isLibraryLoaded('week_assets');
\t\t}
\t\t
\t\tif (!loaded)
\t\t\treturn new LoadingState(target, stopMusic, directory);
\t\t#end"""
    if disabled_gate in loading_source:
        loading_source = loading_source.replace(disabled_gate, enabled_gate, 1)
    elif enabled_gate not in loading_source:
        raise RuntimeError("Could not enable LoadingState's existing HTML5 song preload gate.")

    disabled_helpers = """\t/*#if NO_PRELOAD_ALL
\tstatic function isSoundLoaded(path:String):Bool
\t{
\t\ttrace(path);
\t\treturn Assets.cache.hasSound(path);
\t}
\t
\tstatic function isLibraryLoaded(library:String):Bool
\t{
\t\treturn Assets.getLibrary(library) != null;
\t}
\t#end*/"""
    enabled_helpers = """\t#if NO_PRELOAD_ALL
\tstatic function isSoundLoaded(path:String):Bool
\t{
\t\ttrace(path);
\t\treturn Assets.cache.hasSound(path);
\t}
\t
\tstatic function isLibraryLoaded(library:String):Bool
\t{
\t\treturn Assets.getLibrary(library) != null;
\t}
\t#end"""
    if disabled_helpers in loading_source:
        loading_source = loading_source.replace(disabled_helpers, enabled_helpers, 1)
    elif enabled_helpers not in loading_source:
        raise RuntimeError("Could not enable LoadingState's existing HTML5 preload helpers.")
    loading_file.write_text(loading_source, encoding="utf-8")

    discord_file = engine / "source/backend/Discord.hx"
    original = discord_file.read_text(encoding="utf-8")
    marker = "// HTML5 Discord RPC stub"
    if marker not in original:
        stub = """#if html5
package backend;

// HTML5 Discord RPC stub. The upstream implementation needs native C++ APIs.
class DiscordClient
{
    public static var isInitialized:Bool = false;
    public static var clientID:String = "863222024192262205";
    public static function check():Void {}
    public static function prepare():Void {}
    public static function shutdown():Void { isInitialized = false; }
    public static function initialize():Void {}
    public static function changePresence(?details:String = "In the Menus", ?state:Null<String>, ?smallImageKey:String, ?hasStartTimestamp:Bool, ?endTimestamp:Float):Void {}
    public static function updatePresence():Void {}
    public static function resetClientID():Void {}
    public static function loadModRPC():Void {}
    public static function addLuaCallbacks(lua:Dynamic):Void {}
}
#else
"""
        discord_file.write_text(stub + original.rstrip() + "\n#end\n", encoding="utf-8")

    # Preserve the original OGG files when Psych's normal SOUND_EXT is MP3.
    paths_file = engine / "source/backend/Paths.hx"
    source = paths_file.read_text(encoding="utf-8")
    marker = "// HTML5 OGG fallback"
    if marker not in source:
        old = """\t\tvar gottenPath:String = '$key.$SOUND_EXT';
\t\tif(path != null) gottenPath = '$path/$gottenPath';
\t\tgottenPath = getPath(gottenPath, SOUND, library);
\t\tgottenPath = gottenPath.substring(gottenPath.indexOf(':') + 1, gottenPath.length);
\t\t// trace(gottenPath);
\t\tif(!currentTrackedSounds.exists(gottenPath))
\t\t{
\t\t\tvar retKey:String = (path != null) ? '$path/$key' : key;
\t\t\tretKey = ((path == 'songs') ? 'songs:' : '') + getPath('$retKey.$SOUND_EXT', SOUND, library);
\t\t\tif(OpenFlAssets.exists(retKey, SOUND))
\t\t\t{
\t\t\t\tcurrentTrackedSounds.set(gottenPath, OpenFlAssets.getSound(retKey));
\t\t\t\t//trace('precached vanilla sound: $retKey');
\t\t\t}
\t\t}
"""
        new = """\t\tvar assetPath:String = (path != null) ? '$path/$key' : key;
\t\tvar gottenPath:String = getPath('$assetPath.$SOUND_EXT', SOUND, library);
\t\tgottenPath = gottenPath.substring(gottenPath.indexOf(':') + 1, gottenPath.length);
\t\tvar retKey:String = ((path == 'songs') ? 'songs:' : '') + getPath('$assetPath.$SOUND_EXT', SOUND, library);
\t\t#if html5
\t\t// HTML5 OGG fallback: preserve MP3 preference, then use packaged OGG.
\t\tif(!OpenFlAssets.exists(retKey, SOUND))
\t\t{
\t\t\tvar oggPath:String = getPath('$assetPath.ogg', SOUND, library);
\t\t\tvar oggKey:String = ((path == 'songs') ? 'songs:' : '') + oggPath;
\t\t\tif(OpenFlAssets.exists(oggKey, SOUND))
\t\t\t{
\t\t\t\tgottenPath = oggPath.substring(oggPath.indexOf(':') + 1, oggPath.length);
\t\t\t\tretKey = oggKey;
\t\t\t}
\t\t}
\t\t#end
\t\tif(!currentTrackedSounds.exists(gottenPath))
\t\t{
\t\t\tif(OpenFlAssets.exists(retKey, SOUND))
\t\t\t{
\t\t\t\tcurrentTrackedSounds.set(gottenPath, OpenFlAssets.getSound(retKey));
\t\t\t\t//trace('precached vanilla sound: $retKey');
\t\t\t}
\t\t}
"""
        if source.count(old) != 1:
            raise RuntimeError("Could not locate Psych Engine's unique sound resolver block.")
        paths_file.write_text(source.replace(old, new, 1), encoding="utf-8")

    # Embedded FlxAnimate metadata must use OpenFL assets rather than sys.io.File.
    paths_source = paths_file.read_text(encoding="utf-8")
    if "OpenFlAssets.getText(Std.string(spriteJson))" not in paths_source:
        sprite_old = "spriteJson = File.getContent(spriteJson);"
        anim_old = "animationJson = File.getContent(animationJson);"
        if paths_source.count(sprite_old) != 1 or paths_source.count(anim_old) != 1:
            raise RuntimeError("Could not find both FlxAnimate metadata file reads in Paths.hx.")
        paths_source = paths_source.replace(
            sprite_old,
            "#if sys\n\t\t\tspriteJson = File.getContent(spriteJson);\n\t\t#else\n\t\t\tspriteJson = OpenFlAssets.getText(Std.string(spriteJson));\n\t\t#end",
            1,
        )
        paths_source = paths_source.replace(
            anim_old,
            "#if sys\n\t\t\tanimationJson = File.getContent(animationJson);\n\t\t#else\n\t\t\tanimationJson = OpenFlAssets.getText(Std.string(animationJson));\n\t\t#end",
            1,
        )
        paths_file.write_text(paths_source, encoding="utf-8")

    # Lime 8.1.2 otherwise starts every default-library preload request at once.
    # This mod has thousands of shared assets, so cap concurrent downloads and
    # retry transient browser/CDN image failures before aborting the whole game.
    lime_output = subprocess.run(
        ["haxelib", "path", "lime"], check=True, text=True, capture_output=True
    ).stdout
    lime_root = None
    for raw in lime_output.splitlines():
        value = raw.strip()
        if value.startswith("-cp "):
            value = value[4:].strip()
        candidate = Path(value) if value and not value.startswith("-") else None
        if candidate is not None:
            if (candidate / "lime/utils/AssetLibrary.hx").is_file():
                lime_root = candidate
                break
            if (candidate / "src/lime/utils/AssetLibrary.hx").is_file():
                lime_root = candidate / "src"
                break
    if lime_root is None:
        raise RuntimeError("Could not resolve Lime Haxelib AssetLibrary.hx path.")
    asset_library_file = lime_root / "lime/utils/AssetLibrary.hx"
    asset_library_source = asset_library_file.read_text(encoding="utf-8")
    preload_marker = "// HTML5 bounded/retrying preloader"
    if preload_marker not in asset_library_source:
        preload_pattern = re.compile(
            r"\t\t\tfor \(id in preload\.keys\(\)\)\n.*?\n\t\t\t__assetLoaded\(null\);",
            re.S,
        )
        preload_replacement = """			// HTML5 bounded/retrying preloader
			// Avoid launching thousands of HTTP/Image requests simultaneously.
			var preloadQueue:Array<String> = [];
			for (id in preload.keys())
			{
				if (!preload.get(id)) continue;
				var assetType = types.get(id);
				if (assetType == BINARY || assetType == FONT || assetType == IMAGE || assetType == MUSIC || assetType == SOUND || assetType == TEXT)
				{
					assetsTotal++;
					preloadQueue.push(id);
				}
			}

			var nextAsset:Int = 0;
			var activeLoads:Int = 0;
			var maxConcurrentLoads:Int = 8;
			var maxLoadRetries:Int = 2;
			var preloadFailed:Bool = false;
			var startQueuedLoads:Void->Void = null;
			var loadQueuedAsset:String->Int->Void = null;

			loadQueuedAsset = function(id:String, attempt:Int):Void
			{
				if (preloadFailed) return;

				var future:Dynamic = null;
				var completeHandler:Dynamic->Void = null;
				var errorHandler:Dynamic->Void = null;
				var recoverLoadError:Bool = false;

				switch (types.get(id))
				{
					case BINARY:
						future = loadBytes(id);
						completeHandler = function(data) loadBytes_onComplete(id, data);
						errorHandler = function(error) load_onError(id, error);

					case FONT:
						future = loadFont(id);
						completeHandler = function(data) loadFont_onComplete(id, data);
						errorHandler = function(error) load_onError(id, error);

					case IMAGE:
						if (attempt == 0)
						{
							future = loadImage(id);
						}
						else
						{
							var retryPath = getPath(id);
							var separator = retryPath.indexOf("?") >= 0 ? "&" : "?";
							future = Image.loadFromFile(retryPath + separator + "il-retry=" + attempt);
						}
						completeHandler = function(data) loadImage_onComplete(id, data);
						errorHandler = function(error) load_onError(id, error);

					case MUSIC, SOUND:
						future = loadAudioBuffer(id);
						completeHandler = function(data) loadAudioBuffer_onComplete(id, data);
						errorHandler = function(error) loadAudioBuffer_onError(id, error);
						recoverLoadError = true;

					case TEXT:
						future = loadText(id);
						completeHandler = function(data) loadText_onComplete(id, data);
						errorHandler = function(error) load_onError(id, error);

					default:
						activeLoads--;
						return;
				}

				future.onProgress(load_onProgress.bind(id));
				future.onComplete(function(data)
				{
					completeHandler(data);
					activeLoads--;
					startQueuedLoads();
				});
				future.onError(function(error)
				{
					if (attempt < maxLoadRetries)
					{
						Log.warn("Retrying preload asset " + id + " after a load failure (attempt " + (attempt + 1) + "): " + Std.string(error));
						haxe.Timer.delay(function()
						{
							loadQueuedAsset(id, attempt + 1);
						}, 400 * (attempt + 1));
					}
					else if (recoverLoadError)
					{
						errorHandler(error);
						activeLoads--;
						startQueuedLoads();
					}
					else
					{
						preloadFailed = true;
						activeLoads--;
						errorHandler(error);
					}
				});
			};

			startQueuedLoads = function():Void
			{
				while (!preloadFailed && activeLoads < maxConcurrentLoads && nextAsset < preloadQueue.length)
				{
					var id = preloadQueue[nextAsset++];
					activeLoads++;
					loadQueuedAsset(id, 0);
				}
			};

			__assetLoaded(null);
			startQueuedLoads();"""
        asset_library_source, replaced = preload_pattern.subn(preload_replacement, asset_library_source, count=1)
        if replaced != 1:
            raise RuntimeError("Could not patch Lime's unique AssetLibrary preload loop.")
        asset_library_file.write_text(asset_library_source, encoding="utf-8")

    # Lime bundles Howler.js 2.2.4. Its _emit() drains matching queued
    # events synchronously through recursive _loadQueue() calls. A large batch
    # of queued volume changes can overflow the JS stack during startup.
    # Keep the same queue order/actions, but yield between matching events.
    howler_file = lime_root.parent / "dependencies/howler.min.js"
    if not howler_file.is_file():
        howler_file = lime_root.parent.parent / "dependencies/howler.min.js"
    if not howler_file.is_file():
        raise RuntimeError("Could not locate Lime's bundled dependencies/howler.min.js.")
    howler_source = howler_file.read_text(encoding="utf-8")
    old_queue = "_loadQueue:function(e){var n=this;if(n._queue.length>0){var o=n._queue[0];o.event===e&&(n._queue.shift(),n._loadQueue()),e||o.action()}return n}"
    new_queue = "_loadQueue:function(e){var n=this;if(n._queue.length>0){var o=n._queue[0];o.event===e&&(n._queue.shift(),setTimeout(function(){n._loadQueue()},0)),e||o.action()}return n}"
    if new_queue not in howler_source:
        if old_queue not in howler_source:
            raise RuntimeError("Could not find Lime Howler's expected _loadQueue implementation.")
        howler_source = howler_source.replace(old_queue, new_queue, 1)
        howler_file.write_text(howler_source, encoding="utf-8")
    print("Patched Lime Howler queue to avoid recursive volume-event stack overflow.")

    # Patch the FlxAnimate Haxelib source selected in this workflow.
    haxelib_output = subprocess.run(
        ["haxelib", "path", "flxanimate"], check=True, text=True, capture_output=True
    ).stdout
    library_root = None
    for raw in haxelib_output.splitlines():
        value = raw.strip()
        if value.startswith("-cp "):
            value = value[4:].strip()
        if value and not value.startswith("-") and Path(value).is_dir():
            library_root = Path(value)
            break
    if library_root is None:
        raise RuntimeError("Could not resolve FlxAnimate Haxelib path.")
    animate_file = library_root / "flxanimate/FlxAnimate.hx"
    animate_source = animate_file.read_text(encoding="utf-8")
    if "Assets.getText(Std.string(myJson))" not in animate_source:
        old_json = "if(trimmed == '.json') myJson = sys.io.File.getContent(myJson); //is a path"
        new_json = """if(trimmed == '.json') //is a path
\t\t\t{
\t\t\t\t#if sys
\t\t\t\tmyJson = sys.io.File.getContent(myJson);
\t\t\t\t#else
\t\t\t\tmyJson = Assets.getText(Std.string(myJson));
\t\t\t\t#end
\t\t\t}"""
        old_data = "myData = sys.io.File.getContent(pathOrStr);"
        new_data = """#if sys
\t\t\tmyData = sys.io.File.getContent(pathOrStr);
\t\t\t#else
\t\t\tmyData = Assets.getText(pathOrStr);
\t\t\t#end"""
        if animate_source.count(old_json) != 1 or animate_source.count(old_data) != 2:
            raise RuntimeError("Unexpected FlxAnimate source layout; refusing to apply a broad patch.")
        animate_source = animate_source.replace(old_json, new_json, 1).replace(old_data, new_data)
        animate_file.write_text(animate_source, encoding="utf-8")

    renderer_file = library_root / "flxanimate/display/FlxAnimateFilterRenderer.hx"
    renderer = renderer_file.read_text(encoding="utf-8")
    if "import lime._internal.graphics.ImageCanvasUtil;" not in renderer:
        renderer = renderer.replace(
            "import lime.graphics.cairo.Cairo;",
            "import lime._internal.graphics.ImageCanvasUtil;\nimport lime.graphics.cairo.Cairo;",
            1,
        )
    if "@:access(lime.graphics.ImageBuffer)" not in renderer:
        renderer = renderer.replace(
            "class FlxAnimateFilterRenderer",
            "@:access(lime.graphics.ImageBuffer)\nclass FlxAnimateFilterRenderer",
            1,
        )
    renderer_file.write_text(renderer, encoding="utf-8")

    # A few editor/log APIs are sys-only or have changed in the pinned Flixel.
    editor = engine / "source/states/editors/CharacterEditorState.hx"
    text = editor.read_text(encoding="utf-8")
    scan = "\t\tvar foldersToCheck:Array<String> = Mods.directoriesWithFile(Paths.getSharedPath(), 'characters/');"
    if scan in text:
        text = text.replace(scan, "#if sys\n" + scan, 1)
        end = "\t\t\t\t}\n\n\t\tif(characterList.length < 1)"
        if text.count(end) != 1:
            raise RuntimeError("Could not close CharacterEditorState's sys-only file scan.")
        text = text.replace(end, "\t\t\t\t}\n\t\t#end\n\n\t\tif(characterList.length < 1)", 1)
        editor.write_text(text, encoding="utf-8")
    elif "#if sys\n" + scan not in text:
        raise RuntimeError("CharacterEditorState source layout differs from the expected Psych 0.7.3 revision.")

    cool = engine / "source/backend/CoolUtil.hx"
    cool_text = cool.read_text(encoding="utf-8")
    if "FlxG.error(" in cool_text:
        cool.write_text(cool_text.replace("FlxG.error(", "FlxG.log.error("), encoding="utf-8")

    for name in ("GraphicsSettingsSubState.hx", "VisualsUISubState.hx", "GameplaySettingsSubState.hx"):
        path = engine / "source/options" / name
        text = path.read_text(encoding="utf-8")
        text = text.replace("var option:Option =", "var option:options.Option =")
        text = text.replace("new Option(", "new options.Option(")
        path.write_text(text, encoding="utf-8")


    # Replace the stock Psych main-menu buttons with the mod's original
    # Legacy menu panel, button atlas, labels, and menu icon artwork. Navigation
    # still switches into the corresponding Psych Engine gameplay states.
    main_menu_file = engine / "source/states/MainMenuState.hx"
    main_menu = main_menu_file.read_text(encoding="utf-8")
    if "IMPOSTOR_LEGACY_MOD_MENU" not in main_menu:
        option_block = re.compile(r"\tvar optionShit:Array<String> = \[.*?\n\t\];", re.S)
        option_replacement = """\t// IMPOSTOR_LEGACY_MOD_MENU
\tvar optionShit:Array<String> = [
\t\t'story_mode',
\t\t'freeplay',
\t\t#if ACHIEVEMENTS_ALLOWED 'awards', #end
\t\t'credits',
\t\t'options'
\t];
\tvar menuIconNames:Array<String> = [
\t\t'legacy',
\t\t'freeplay',
\t\t#if ACHIEVEMENTS_ALLOWED 'awards', #end
\t\t'credits',
\t\t'options'
\t];
\tvar menuLabelNames:Array<String> = [
\t\t'LEGACY',
\t\t'FREEPLAY',
\t\t#if ACHIEVEMENTS_ALLOWED 'AWARDS', #end
\t\t'CREDITS',
\t\t'OPTIONS'
\t];
\tvar menuLabelObjects:Array<FlxText> = [];"""
        main_menu, option_count = option_block.subn(option_replacement, main_menu, count=1)
        if option_count != 1:
            raise RuntimeError("Could not replace the stock MainMenuState option list.")

        main_menu = main_menu.replace(
            "import options.OptionsState;",
            "import options.OptionsState;\nimport flixel.text.FlxText;\nimport flixel.util.FlxColor;",
            1,
        )
        main_menu = main_menu.replace("\tvar magenta:FlxSprite;\n\tvar camFollow:FlxObject;\n", "", 1)

        create_pattern = re.compile(
            r"\t\tvar yScroll:Float = .*?\n\t\tchangeItem\(\);",
            re.S,
        )
        create_replacement = """\t\t// Original Impostor Legacy background and menu artwork.
\t\tvar bg:FlxSprite = new FlxSprite().loadGraphic(Paths.image('menuBG'));
\t\tbg.setGraphicSize(FlxG.width, FlxG.height);
\t\tbg.updateHitbox();
\t\tbg.screenCenter();
\t\tbg.scrollFactor.set();
\t\tadd(bg);

\t\tvar shade:FlxSprite = new FlxSprite().makeGraphic(FlxG.width, FlxG.height, FlxColor.BLACK);
\t\tshade.alpha = 0.18;
\t\tshade.scrollFactor.set();
\t\tadd(shade);

\t\tvar logo:FlxSprite = new FlxSprite(28, 22).loadGraphic(Paths.image('menu/main/logoStatic'));
\t\tlogo.setGraphicSize(Std.int(logo.width * 0.34));
\t\tlogo.updateHitbox();
\t\tlogo.scrollFactor.set();
\t\tadd(logo);

\t\tvar vignette:FlxSprite = new FlxSprite().loadGraphic(Paths.image('menu/main/vignette'));
\t\tvignette.setGraphicSize(FlxG.width, FlxG.height);
\t\tvignette.updateHitbox();
\t\tvignette.scrollFactor.set();
\t\tadd(vignette);

\t\tvar tablet:FlxSprite = new FlxSprite(0, 0).loadGraphic(Paths.image('menu/main/tablet'));
\t\ttablet.setGraphicSize(Std.int(tablet.width * 0.91));
\t\ttablet.updateHitbox();
\t\ttablet.screenCenter();
\t\ttablet.scrollFactor.set();
\t\tadd(tablet);

\t\tmenuItems = new FlxTypedGroup<FlxSprite>();
\t\tadd(menuItems);

\t\tfor (i in 0...optionShit.length)
\t\t{
\t\t\tvar menuItem:FlxSprite = new FlxSprite(0, 0);
\t\t\tmenuItem.antialiasing = ClientPrefs.data.antialiasing;
\t\t\tmenuItem.frames = Paths.getSparrowAtlas('menu/main/new buttons and stuff');
\t\t\tmenuItem.animation.addByPrefix('idle', 'Big_buttonEVIL instance 10048', 24, false);
\t\t\tmenuItem.animation.addByPrefix('selected', 'Big_buttonEVIL_confirm instance 10048', 24, false);
\t\t\tmenuItem.animation.play('idle');
\t\t\tmenuItem.setGraphicSize(Std.int(menuItem.width * 0.66));
\t\t\tmenuItem.updateHitbox();
\t\t\tmenuItem.x = tablet.x + 37;
\t\t\tmenuItem.y = (FlxG.height - (menuItem.height + ((optionShit.length - 1) * 87))) * 0.5 + (i * 87);
\t\t\tmenuItem.scrollFactor.set();
\t\t\tmenuItems.add(menuItem);

\t\t\tvar icon:FlxSprite = new FlxSprite(menuItem.x + 18, menuItem.y + 23);
\t\t\ticon.loadGraphic(Paths.image('icons/menu/icon-' + menuIconNames[i]));
\t\t\ticon.setGraphicSize(Std.int(icon.width * 0.25));
\t\t\ticon.updateHitbox();
\t\t\ticon.scrollFactor.set();
\t\t\tadd(icon);

\t\t\tvar label:FlxText = new FlxText(menuItem.x + 108, menuItem.y + 28, 250, menuLabelNames[i], 26);
\t\t\tlabel.setFormat('VCR OSD Mono', 26, FlxColor.WHITE, LEFT);
\t\t\tlabel.scrollFactor.set();
\t\t\tadd(label);
\t\t\tmenuLabelObjects.push(label);
\t\t}

\t\tvar instructions:FlxSprite = new FlxSprite(35, FlxG.height - 62).loadGraphic(Paths.image('menu/main/inst'));
\t\tinstructions.setGraphicSize(Std.int(instructions.width * 0.62));
\t\tinstructions.updateHitbox();
\t\tinstructions.scrollFactor.set();
\t\tadd(instructions);

\t\tchangeItem();"""
        main_menu, create_count = create_pattern.subn(create_replacement, main_menu, count=1)
        if create_count != 1:
            raise RuntimeError("Could not replace the stock MainMenuState visual layout.")

        # The mod menu is screen-fixed; it does not use the stock camera-scroll list.
        main_menu = main_menu.replace("\n\t\tFlxG.camera.follow(camFollow, null, 9);", "", 1)
        main_menu = main_menu.replace(
            """\t\t\t\t\tif (ClientPrefs.data.flashing)
\t\t\t\t\t\tFlxFlicker.flicker(magenta, 1.1, 0.15, false);

""",
            "",
            1,
        )

        change_pattern = re.compile(r"\tfunction changeItem\(huh:Int = 0\)\n\t\{.*?\n\t\}", re.S)
        change_replacement = """\tfunction changeItem(huh:Int = 0)
\t{
\t\tFlxG.sound.play(Paths.sound('scrollMenu'));
\t\tmenuItems.members[curSelected].animation.play('idle');
\t\tcurSelected += huh;

\t\tif (curSelected >= menuItems.length)
\t\t\tcurSelected = 0;
\t\tif (curSelected < 0)
\t\t\tcurSelected = menuItems.length - 1;

\t\tmenuItems.members[curSelected].animation.play('selected');
\t\tfor (i in 0...menuLabelObjects.length)
\t\t\tmenuLabelObjects[i].color = (i == curSelected) ? FlxColor.YELLOW : FlxColor.WHITE;
\t}"""
        main_menu, change_count = change_pattern.subn(change_replacement, main_menu, count=1)
        if change_count != 1:
            raise RuntimeError("Could not replace the stock MainMenuState selection handler.")

        main_menu_file.write_text(main_menu, encoding="utf-8")

    # Restore the source project's original MotorFrog title sequence. The
    # intro is beat-synced text and Legacy artwork, so it works without the
    # desktop-only video backend.
    title_state_file = engine / "source/states/TitleState.hx"
    title_state = title_state_file.read_text(encoding="utf-8")
    if "MOTORFROG_LEGACY_INTRO" not in title_state:
        old_intro_art = "ngSpr = new FlxSprite(0, FlxG.height * 0.52).loadGraphic(Paths.image('newgrounds_logo'));"
        new_intro_art = "ngSpr = new FlxSprite(0, FlxG.height * 0.52).loadGraphic(Paths.image('menu/title/funkin'));"
        if title_state.count(old_intro_art) != 1:
            raise RuntimeError("Could not find Psych TitleState's intro logo to replace with the original Legacy artwork.")
        title_state = title_state.replace(old_intro_art, new_intro_art, 1)

        beat_pattern = re.compile(r"\\t\\t\\tswitch \\(sickBeats\\)\\n\\t\\t\\t\\{.*?\\n\\t\\t\\t\\}", re.S)
        beat_replacement = """\\t\\t\\t// MOTORFROG_LEGACY_INTRO: original beat-synced MotorFrog title sequence.
\\t\\t\\tswitch (sickBeats)
\\t\\t\\t{
\\t\\t\\t\\tcase 1:
\\t\\t\\t\\t\\tFlxG.sound.playMusic(Paths.music('freakyMenu'), 0);
\\t\\t\\t\\t\\tFlxG.sound.music.fadeIn(4, 0, 0.7);
\\t\\t\\t\\tcase 2:
\\t\\t\\t\\t\\tcreateCoolText(['MOTORFROG']);
\\t\\t\\t\\tcase 4:
\\t\\t\\t\\t\\taddMoreText('presents');
\\t\\t\\t\\tcase 5:
\\t\\t\\t\\t\\tdeleteCoolText();
\\t\\t\\t\\tcase 6:
\\t\\t\\t\\t\\tcreateCoolText(['This is a mod to'], -40);
\\t\\t\\t\\tcase 8:
\\t\\t\\t\\t\\taddMoreText('This game right below lol', -40);
\\t\\t\\t\\t\\tngSpr.visible = true;
\\t\\t\\t\\tcase 9:
\\t\\t\\t\\t\\tdeleteCoolText();
\\t\\t\\t\\t\\tngSpr.visible = false;
\\t\\t\\t\\tcase 10:
\\t\\t\\t\\t\\tif (curWacky.length > 0 && curWacky[0] != null)
\\t\\t\\t\\t\\t\\tcreateCoolText([curWacky[0]]);
\\t\\t\\t\\tcase 12:
\\t\\t\\t\\t\\tif (curWacky.length > 1 && curWacky[1] != null)
\\t\\t\\t\\t\\t\\taddMoreText(curWacky[1]);
\\t\\t\\t\\tcase 13:
\\t\\t\\t\\t\\tdeleteCoolText();
\\t\\t\\t\\tcase 14:
\\t\\t\\t\\t\\taddMoreText('VS');
\\t\\t\\t\\tcase 15:
\\t\\t\\t\\t\\taddMoreText('IMPOSTOR');
\\t\\t\\t\\tcase 16:
\\t\\t\\t\\t\\taddMoreText('LEGACY');
\\t\\t\\t\\tcase 17:
\\t\\t\\t\\t\\tskipIntro();
\\t\\t\\t}"""
        title_state, beat_count = beat_pattern.subn(beat_replacement, title_state, count=1)
        if beat_count != 1:
            raise RuntimeError("Could not replace the Psych title beat sequence with the MotorFrog intro.")
        title_state_file.write_text(title_state, encoding="utf-8")


def prepare(engine: Path, mod: Path) -> dict:
    assets = engine / "assets"
    shared = assets / "shared"
    shared.mkdir(parents=True, exist_ok=True)

    counts = {}
    for directory in SHARED_DIRS:
        counts[directory] = overlay(mod / directory, shared / directory)

    counts["songs"] = overlay(mod / "songs", assets / "songs")
    counts["week_assets"] = overlay(mod / "week_assets", assets / "week_assets")
    counts["fonts"] = overlay(mod / "fonts", assets / "fonts")

    # Normalize week metadata to avoid null prerequisite fields crashing the
    # browser story/freeplay menus. Retain all original week names and content.
    weeks = shared / "weeks"
    if weeks.is_dir():
        for path in weeks.glob("*.json"):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(item, dict):
                if not isinstance(item.get("weekBefore"), str):
                    item["weekBefore"] = ""
                if not isinstance(item.get("weekCharacters"), list) or len(item["weekCharacters"]) < 3:
                    item["weekCharacters"] = ["dad", "bf", "gf"]
                if not isinstance(item.get("difficulties"), str):
                    item["difficulties"] = ""
                path.write_text(json.dumps(item, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

        week_list = weeks / "weekList.txt"
        if not week_list.exists():
            names = [p.stem for p in sorted(weeks.glob("*.json"))]
            week_list.write_text("\n".join(names) + ("\n" if names else ""), encoding="utf-8")

    videos = []
    for p in (mod / "videos").rglob("*") if (mod / "videos").is_dir() else []:
        if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS:
            videos.append(p.relative_to(mod).as_posix())

    # Keep a clean report of unsupported desktop-only execution features.
    lua_files = list(mod.rglob("*.lua"))
    hx_files = list(mod.rglob("*.hx"))
    shader_files = list(mod.rglob("*.frag"))
    audio_files = [p for p in mod.rglob("*") if p.is_file() and p.suffix.lower() in {".ogg", ".mp3"}]

    patch_browser_engine(engine)

    shared_file_count = sum(1 for p in shared.rglob("*") if p.is_file())
    shared_bytes = sum(p.stat().st_size for p in shared.rglob("*") if p.is_file())
    songs_dir = assets / "songs"
    songs_file_count = sum(1 for p in songs_dir.rglob("*") if p.is_file()) if songs_dir.exists() else 0
    songs_bytes = sum(p.stat().st_size for p in songs_dir.rglob("*") if p.is_file()) if songs_dir.exists() else 0
    report = {
        "modFolder": mod.name,
        "engine": "ShadowMario/FNF-PsychEngine",
        "engineVersion": "0.7.3",
        "sourceFilesCopied": counts,
        "embeddedSharedFiles": shared_file_count,
        "embeddedSharedBytes": shared_bytes,
        "embeddedSongFiles": songs_file_count,
        "embeddedSongBytes": songs_bytes,
        "luaScriptFiles": len(lua_files),
        "haxeScriptFilesInMod": [p.relative_to(mod).as_posix() for p in hx_files],
        "shaderFiles": len(shader_files),
        "audioFiles": len(audio_files),
        "videoFilesNotEnabledForHtml5": videos,
        "html5Limitations": [
            "Psych Engine's desktop LuaJIT/mod-folder loader is disabled for HTML5; the original Lua scripts are packaged as assets but do not execute.",
            "The upstream 0.7.3 video backend is not enabled for HTML5; source video cutscenes are reported but not played.",
            "Mod-specific Haxe snippets are not compiled as engine source automatically.",
        ],
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", required=True, type=Path)
    parser.add_argument("--package", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    engine = args.engine.resolve()
    package = args.package.resolve()
    if not (engine / "Project.xml").is_file():
        raise FileNotFoundError(f"Psych Engine source missing at {engine}")
    with tempfile.TemporaryDirectory(prefix="impostor-legacy-") as temp:
        extracted = Path(temp)
        safe_extract(package, extracted)
        mod = find_mod_root(extracted)
        report = prepare(engine, mod)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
