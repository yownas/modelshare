Share model files knowing only their SHA-256.

pip install libtorrent pynacl

python modelshare.py seed [<file|folder> ...]   # add and seed
python modelshare.py seed                             # seed everything added before

python modelshare.py get <sha256> [-o output-folder]
