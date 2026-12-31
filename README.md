Share model files knowing only their SHA-256.

Setup:
```
pip install libtorrent pynacl
```

Server:
```
python modelshare.py seed [<file|folder> ...]   # add and seed
python modelshare.py seed                       # seed everything added before
```

Client:
```
python modelshare.py get <sha256> [filename] [-o output-folder]
```
