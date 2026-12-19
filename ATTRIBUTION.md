# Attribution and licensing

Historical Imagery Browser is an independent QGIS plugin maintained by
[mohammadyazdaniz](https://github.com/mohammadyazdaniz/).
Plugin code, the built-in protocol port and the original icon are distributed under
**GPL-3.0-or-later**; see the complete license in `LICENSE`. The plugin is provided
without warranty.

## GEHistoricalImagery

The plugin's built-in Python protocol engine in `pb.py`, `net.py`, `geo.py`,
`keyhole.py`, `wayback.py` and `jobs.py` is a port of the protocol logic of
**GEHistoricalImagery**, developed by **Mbucari and contributors**:

- Source: https://github.com/Mbucari/GEHistoricalImagery
- License: https://github.com/Mbucari/GEHistoricalImagery/blob/master/LICENSE.txt (GNU GPL version 3)
- Releases: https://github.com/Mbucari/GEHistoricalImagery/releases
- Documentation: https://github.com/Mbucari/GEHistoricalImagery/tree/master/docs

The port targets upstream version 0.7.1 behaviour for Google Earth Time Machine and
Esri World Imagery Wayback: dbRoot/quadtree packet parsing, dated tile selection,
asset download, WMTS capabilities, tile maps, capture-date metadata, availability
queries, date matching and output conventions. The port is rewritten in Python using
only QGIS-bundled modules; no upstream executable or C# source is bundled in this
package. Upstream is licensed GPLv3; this plugin as a whole is distributed under
GPL-3.0-or-later and its complete corresponding source is the public repository.
This project does not imply endorsement by the upstream author, QGIS, Google, Esri,
or their imagery suppliers.

As in upstream, the provider wire format uses a weak XOR stream obfuscation
(`Decrypt`/`Encode` in upstream `DbRoot.cs`) for dbRoot, packets and assets, keyed
from `encryption_data` bytes. This is not real cryptography; the port reproduces it
only for protocol compatibility. Upstream uses SHA-1 for disk cache filenames only;
this plugin uses SHA-256 for cache filenames. Neither is used for authentication or
secret storage.

QGIS supplies the Python/Qt interface and GDAL/NumPy bindings. These are external
runtime dependencies bundled with QGIS, not packaged by this plugin. Their licenses
remain with their respective projects: https://qgis.org/license/ and
https://gdal.org/en/stable/license.html.

## Imagery is licensed separately

The GPL licenses software, not the imagery downloaded through it. Provider imagery
and associated metadata retain their owners' copyrights and restrictions. Keep
required source/copyright attribution (TM provider copyright strings are shown in
date lookups), and obtain the permissions needed for your use. No token requirement
does not mean unrestricted downloading or redistribution.

- Google Earth terms: https://www.google.com/help/terms_maps-earth/
- Google Geo permissions: https://about.google/brand-resource-center/products-and-services/geo-guidelines/
- Esri Wayback terms reference: https://github.com/Esri/wayback-core#terms-and-conditions
- Example Wayback item terms (including offline tile export restrictions): https://www.arcgis.com/home/item.html?id=ea8a39aa702a48ec8972ef969b2bf3aa

Google Earth's terms prohibit mass downloads and restrict copying and redistribution.
The cited Esri Wayback item says its layer is not intended for exporting tiles for
offline use. Check the terms applicable to the exact service, imagery and use case;
a license for this plugin does not override those terms. This package contains no
provider imagery, imagery caches or credentials.
