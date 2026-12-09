\# Static files, dashboard and playground (`feat/static-files`)



\## Quick start

```bat

python -m http\_server.server

```

Open http://127.0.0.1:8080/. Use `--port 9000` if 8080 is busy. Always open the pages through the server, never directly from disk.



| Page | Purpose |

|---|---|

| `/` | Home page, security lab, file lab |

| `/dashboard.html` | Live metrics, traffic generator, A/B benchmark |

| `/playground.html` | Build and send HTTP requests, inspect responses |

| `/files/` | Directory listing of sample files |



\## Project map

```

http\_server/

&#x20; static\_files.py     static file handler, security, ETag/304, gzip, ranges, stats

&#x20; routes.py           router (calls serve\_static for "/" and unmatched GET)

&#x20; static/             everything the server serves

&#x20;   index.html  dashboard.html  playground.html

&#x20;   css/style.css     js/common.js  main.js  dashboard.js  playground.js

&#x20;   img/  files/  favicon.ico

tests/test\_static.py  tests for the static handler

```



\## Adding your own files

Copy a file into `http\_server/static/` (for example `img/team.jpg`). It's served at `/img/team.jpg` with the right Content-Type, with no code changes. Keep images under about 500 KB. Names starting with a dot are never served.



\## Settings

Defaults live in `StaticConfig` in `static\_files.py`:

`index\_file`, `autoindex`, `gzip\_enabled`, `gzip\_min\_bytes`, `ranges\_enabled`, `etag\_enabled`, `allow\_dotfiles`, `revalidate\_cache`, `asset\_cache`.

They can be switched at run time (gzip, etag, ranges, autoindex) from the dashboard or with:

```bat

curl.exe -X POST localhost:8080/api/static-config -d "{\\"gzip\\": false}"

```



\## Endpoints

| Method and path | Description |

|---|---|

| `GET /api/static-stats` | Counters: requests, 200/304/206, 403/404, gzip, bytes saved |

| `POST /api/static-config` | JSON booleans `gzip`, `etag`, `ranges`, `autoindex`; 400 on bad input |



The dashboard also expects `GET /api/stats` and `POST /api/settings` from the other branches. Without them it shows client-side measurements.



\## Security behaviour

Traversal (`..`, encoded forms, backslashes), null bytes and hidden files return 403. Missing files return 404. A wrong method on a real file returns 405 with `Allow: GET, HEAD`. The home page has a security lab that tests these live.



\## Troubleshooting

| Problem | Fix |

|---|---|

| Page looks plain | You opened the file from disk; use `http://127.0.0.1:8080/` |

| Old image or CSS shows | Press Ctrl+F5 |

| `Address already in use` | Stop the other server or use `--port` |

| `No module named http\_server` | Run the command from the project folder |



\## Tests

```bat

python -m unittest discover -s tests -v

```

22 tests cover MIME types, traversal, conditional requests, gzip, ranges, errors and the stats endpoints. Two are skipped on Windows (permissions, symlinks).

