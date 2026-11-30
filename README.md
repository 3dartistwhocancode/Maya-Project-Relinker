# Maya Project Relinker (MPR)

**An external-drive path relinking tool for Autodesk Maya.**

Move a Maya project between macOS and Windows without manually reconnecting every supported reference, texture and Alembic cache. Built for artists who carry their projects on USB drives, portable SSDs and HDDs, or move them to another drive or network share.

<p align="center">
  <img src="./cross_platform_maya_path_relinker.png" width="650" alt="Cross-platform external drive path mapping">
</p>
## The problem

The same external drive can have different absolute paths on different computers. Maya scenes may retain the path from the computer on which they were saved, even though the assets still exist on the connected drive.

| Stored path | Current path |
| --- | --- |
| `/Volumes/StudioSSD/MyFilm/scenes/rig.ma` | `E:/MyFilm/scenes/rig.ma` |
| `/Volumes/StudioSSD/MyFilm/sourceimages/body.<UDIM>.exr` | `E:/MyFilm/sourceimages/body.<UDIM>.exr` |
| `/Volumes/StudioSSD/MyFilm/cache/shot.abc` | `E:/MyFilm/cache/shot.abc` |

The same mapping works in reverse, or when Windows assigns a different drive letter (e.g. `E:/MyFilm` to `F:/MyFilm`). MPR changes supported saved paths, not the disk's drive letter, filesystem or mount point.

## Features

- User-defined source and current project roots; the old root need not exist on this computer.
- Recursive Maya ASCII (`.ma`) scanning and targeted reference, texture and Alembic path repair.
- Read-only previews and missing-target checks before edits; no fuzzy filename matching.
- Verified per-file backups, hash checks and temporary-file replacement for disk edits.
- Top-level reference repathing without loading; inspect nested ASCII references before loading.
- Maya file textures, Arnold `aiImage`, image planes, common UDIM and sequence tokens.
- Native `AlembicNode` file and layered file paths.
- In-memory scene tools and report export; never automatically saves the current scene.

## Requirements / status

Autodesk Maya with Python 3 and the relevant Maya or renderer plugins for your scene. No third-party Python packages required. Intended for macOS and Windows; UNC network path mapping is also implemented. This is an experimental preview (v0.1.0). Python compilation and 17 standalone tests passed using synthetic files on Linux, including macOS-to-Windows, Windows-to-macOS, drive-letter changes and backup tests. Maya UI, native reference loading, and real external disks on both operating systems still require integration testing. No guarantee of compatibility with every Maya version or renderer.

## Installation

1. Download `maya_project_relinker.py` and place it in your Maya user scripts folder. To find that folder, run `import maya.cmds as cmds; print(cmds.internalVar(userScriptDir=True))` in Maya's Script Editor (Python tab).
2. Open the Script Editor, select Python and run:

```python
import maya_project_relinker as mpr
mpr.show()
```

Alternatively open the Python file in the Script Editor and execute the entire script. To reload an updated module, use `import importlib; importlib.reload(mpr); mpr.show()`.
<p align="center">
  <img src="./maya_ui.png" width="800" alt="Maya Project Relinker user interface">
</p>
## Quick start: external SSD from Mac to Windows

1. Make an independent backup of the entire project before editing. Work on a copy when possible. Connect the external drive and confirm the current computer can read/write it.
2. In Maya, save any open work and start an untitled scene with no references. Open MPR.
3. Enter **Stored source root**: `/Volumes/StudioSSD/MyFilm` (type the old Mac path even when it cannot be browsed on Windows).
4. Browse **Current project root**: `E:/MyFilm` (use the actual drive letter). Use the matching project folder, not the whole disk. The relative directory structure must be preserved.
5. Preview references (1), textures (8) and Alembic paths (13). Inspect proposed mappings and missing targets. Run the corresponding repair buttons (2, 9, 14) only after reviewing each preview. Each repair rescans before confirmation.
6. Set the Maya project/workspace if needed. Open a scene with references OFF (3), inspect (4), repath unloaded top-level references (5) if needed, select a reference and Load One (6), then Load/Reload All (7) when ready.
7. Inspect loaded textures and Alembic nodes (10, 15). Repath supported writable paths if required (11, 16). Scrub the timeline and verify the scene, then Save Scene As a new version yourself.

For the reverse trip, use `E:/MyFilm` as the stored source and `/Volumes/StudioSSD/MyFilm` as the current root. If different scenes contain multiple old roots, run a separate preview/repair for each verified root. The tool does not automatically detect the drive or follow you between computers.

## Safety and limitations

- Disk repair changes only recognized path tokens in valid-header `.ma` files under the current project folder. It does not rewrite `.mb` interiors or arbitrary reference edits. Existing `.mb` files can be reference targets; supported nodes in an open `.mb` can be inspected/repathed in memory.
- Relative paths and paths outside the specified source root are not automatically rewritten. No automatic workspace setup, file copying, formatting or filesystem conversion. Use a filesystem supported by both computers and keep independent backups.
- File existence, Maya ASCII header checks and nonempty Alembic checks do not prove content validity. Pattern checks establish that at least one tile/frame exists, not completeness. Case-sensitive destinations require matching filenames. Unknown plugin nodes are not covered.
- Referenced texture attributes are protected by default (an advanced opt-in can create reference edits); referenced Alembic nodes are skipped. Repair the source scene instead where possible.
- Disk edits are not Maya-undoable. A batch can partially succeed before a failure; review the report. Backups are named `*.MPR_ORIGINAL_<timestamp>.bak` next to the edited scene. To restore, close Maya scenes that use the file and copy the appropriate backup over the scene after preserving the current version.
- Do not open untrusted Maya scenes. Never disconnect a drive while a repair or Maya save is running.

## Tests

From the repository folder with Python 3:

```sh
python -m unittest discover -s tests -v
```

Tests use temporary synthetic files and do not require Maya. See `MAYA_TEST_CHECKLIST.md` for the remaining manual verification.

## About

Originally developed to solve cross-platform production path issues during a 3D animation thesis, then generalized for other Maya artists. Project design and integration: **3dartistwhocancode**. This is an independent tool, not an Autodesk product. Autodesk and Maya are trademarks of their respective owners.

## License

Distribution license to be selected by the project owner before public source release. No blanket license is assigned in this preview package.
