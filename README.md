# OUP XML / LaTeX Studio

The page can compile LaTeX in the browser with WebAssembly. Windows compilation
needs the local Python backend because a browser page cannot read or execute
files on your computer directly.

On the Windows computer that has the source files and TeX Live, run:

```powershell
py web-compile.py
```

Then open `http://localhost:8000`. The backend serves `index.html` and searches
available local drives for the selected file. It binds only to localhost.
Opening the GitHub Pages URL does not connect it to your local compiler.
When using the WASM compiler from localhost, missing TeX packages such as
`article.cls` are also looked up through the installed TeX Live `kpsewhich`
command.

The backend checks common TeX Live 2029 executable locations. For a custom
installation, set `TEX_EXE_PATH` before starting the server. XML compilation
can be configured with `XML_EXE_PATH`; if it needs the `T:` network share, set
`NET_SHARE_PATH` as well. If package lookup is not detected automatically, set
`KPSEWHICH_PATH` to the TeX Live `kpsewhich.exe` path. `TEX_SEARCH_ROOTS` can add
search folders to the front of the drive search order.
