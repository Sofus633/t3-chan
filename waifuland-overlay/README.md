# Waifuland overlay: persona Talk model menu

Adds a **Talk model** submenu to the Live2D persona right-click menu, so you can change the T3 brain (provider/model) without leaving the avatar. **Close** and **Hide** also dismiss the speech bubbles.

## Apply to a Waifuland source tree

```bash
./apply.sh /path/to/waifuland
```

Then reconfigure (this tree has `CMAKE_SUPPRESS_REGENERATION ON`, so `cmake --build` alone will not pick up the new file) and restart:

```bash
cmake -S /path/to/waifuland -B /path/to/waifuland/build
cmake --build /path/to/waifuland/build
systemctl --user restart waifuland.service
```

On this machine the live binary is `/mnt/games/t3-voice/waifuland/build/bin/waifuland`.
