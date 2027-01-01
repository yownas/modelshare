Share model files knowing only their SHA-256.

Setup:
```
uv pip install -e ".[webui]"    # with the web UI
uv pip install -e .             # library and command line only
```

Server:
```
python modelshare-cli.py seed [<file|folder> ...]   # add and seed
python modelshare-cli.py seed                       # seed everything added before
```

Client:
```
python modelshare-cli.py get <sha256> [filename] [-o output-folder]
```
