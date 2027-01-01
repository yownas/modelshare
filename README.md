Share model files knowing only their SHA-256.

Setup:
```
pip install libtorrent pynacl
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
