# Jev bloodhound

Finds the [@typesafeai](https://x.com/typesafeai) logo hidden in a field of look-alike icons, using [Jev](https://typesafe.ai) as the only thing that ever looks at pixels. Code never sees the picture. It keeps the odds and decides where Jev should sniff next.

**Live replay with the dog:** open `docs/index.html` (or the GitHub Pages site for this repo).

## Result on the contest image

| | |
|---|---|
| Found at | (1184, 611), true center about (1186, 614) |
| Jev calls | 9 |
| Wall time | 1.7 s |
| Lineup check | logo 71%, best random crop 6% |

Three runs in a row landed within 3 px.

## How it works

1. **Smell the target.** The reference logo is repainted in the puzzle's two main colors, measured from both images. No colors are hardcoded.
2. **Sweep.** Overlapping close-up tiles cover the whole field. Each tile gets one Jev Noul, *"Does this tile contain the logo shown in `reference`?"*, sent as parallel requests.
3. **Rank, don't threshold.** Jev's probabilities shift with what else is in the request, so code ranks tiles against each other and keeps the hot ones on a best-first frontier.
4. **Zoom.** The hottest tile is split and sniffed again. A tile's score is its parent's score times how much hotter it is than its siblings, so the right trail gets stronger.
5. **Box.** On a small square crop, a Jev Box returns exact bounds (1 to 3 px error in testing).
6. **Police lineup.** Jev judges the find next to 5 random crops from the same image. It has to clearly beat all of them, or the dog backtracks to the next-hottest tile.

Nothing describes the logo or the puzzle in words. The questions only say "the logo shown in `reference`", so the same code works for any logo in any image.

## Run it

```bash
pip install -r requirements.txt
export TYPESAFE_API_KEY=your_key_here
python jev_bloodhound.py haystack.png logo.jpg
```

It prints every Jev call with its probabilities and timing, saves `found.png`, and writes `trail.json`. Load that into the page with **Load trail.json** to watch the dog replay your run.

## The dog

- `docs/index.html`: 2D replay of the real run, with a cartoon dog.
- `docs/3d.html`: 3D version. Every icon is found in the image and raised as a token. **Watch Jev** replays the real search. **Play the dog** lets you steer (arrows/WASD, Space to sniff) with a hotter-colder meter driven by Jev's real first-pass heat map.

- `docs/film.html`: a short 3D film of the same real run. The dog walks into a forest clearing generated with [World Labs Atlas](https://atlas.worldlabs.ai), crosses the puzzle (laid out on the ground at 16 m wide), and follows Jev's search step by step: scent pillars as tall as each tile's probability, the zoom, the Jev Box, and the police lineup. Add `?rec` to the URL for the frame-exact mode used to record the video.
- `docs/demo.html`: a 75-second demo video of the project. Every one of the 1,463 icons in the puzzle is traced and raised into a stone slab in the same World Labs clearing, and the dog walks the maze while the real code runs beside it: the sweep, the ranking, the zoom, the Jev Box, and the police lineup. It also shows how the world was built with World Labs Atlas: prompt, image and depth, 10 new views, then Gaussian splats. Add `?rec` for frame-exact recording.

### Film credits

- World: generated with World Labs Atlas (text to image, new views, Gaussian splat reconstruction), rendered with [Spark](https://sparkjs.dev) (MIT).
- Dog: ["dog walk"](https://sketchfab.com/3d-models/dog-walk-a025d7e057f5461090a72341a21b4f80) by [HonDaMcd](https://sketchfab.com/HonDaMcd), licensed [CC BY 4.0](http://creativecommons.org/licenses/by/4.0/).
- [three.js](https://threejs.org) (MIT).

Turn on GitHub Pages (Settings → Pages → branch `main`, folder `/docs`) to host them.
