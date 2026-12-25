# Front end mockup, December 2026

A mockup only. Nothing here is imported by the app, and no page changed.

**Open and click it:** https://claude.ai/artifact/4uPfUYvu1cLb6KvEHqpFgi (private to Mike)

`source/` holds the screens as they were written for that design canvas. They need the canvas
to run. `pictures/` holds a picture of each one. A name such as `@s_trailer.jpg@` is a still
or clip from `web/public/showcase/manifest.json` (`s_` a use case or source still, `p_` a frame
of an effect clip, `v_` the clip itself, `l_` a logo from `web/public/model-logos`).

| Screen | Changes compared with the live page |
|---|---|
| 1 Home | One big clip behind the box, settings on one line, the eight models from #592 first |
| 2 Video | Three picture steps replace the empty stage; samples fill the prompt; one searchable model button |
| 3 Image | A wall of pictures that fill the prompt replaces the empty stage |
| 4 Menu | A is today. B is five items with picture menus. Mike removed dropdowns on 2026-11-02, so B needs his say |
| 5 Public page | `/make` in the studio's look |
| 6, 7 | Home and Video on a phone |

Prices are from `pricing.py` on 2026-12-24, at 720p (or a model's lowest size). The sample
prompts on Video and Image were written for the mockup; they are not the prompts that made
those pictures. Generate shows an example and calls nothing.

## Decisions for Mike

1. Menu A or B.
2. Video opens on Grok Imagine 1.5 Lite (26 credits for 5 seconds), so a 100-credit trial covers three clips.
3. Camera moves: a setting in the panel, instead of the row of grey tiles.
4. The public pages move to the studio's look, or keep the serif.
