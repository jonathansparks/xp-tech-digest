# data branch

Written by the Daily pipeline workflow; don't edit by hand.

- `xpdigest.sql`: the whole database as SQL text. Restore with
  `python -m xpdigest.sync restore xpdigest.sql`, or `python -m xpdigest.sync pull` from `main`.
- `digests/`: weekly digest pages, published to GitHub Pages.
