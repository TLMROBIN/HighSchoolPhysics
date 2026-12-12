`parallel.ole` is an Apache-2.0 MTEF test fixture copied from
MTEF-py-FIX 1.0.1 (`tests/data/parallel.mtef`, commit
`08818cf79ee10df67cc804d486c1fd9d772e189d`). Its source equation decodes to
`OC\parallel`; it is used only to test embedded editable formula conversion.
See the repository `THIRD_PARTY.md` and the vendored package's `LICENSE` and
`NOTICE` files.

`legacy-v3.ole` is the `word/embeddings/oleObject144.bin` OLE object extracted
from the school's `2027届高三物理作业5（解析）.docx` (source SHA-256
`0f5571052d54934cf34f69a91dbed3b454d115476d216c2bd6e653830d1aad00`). Its
`Equation Native` stream is MTEF v3 (Equation 3.x), which the vendored v5
parser must reject as `mtef_parse_failed` instead of looping forever in
`readDimensionArrays`. Used only as a regression fixture.
