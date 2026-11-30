# Attribution and licensing

Historical Imagery Browser is an independent QGIS interface maintained by
[mohammadyazdaniz](https://github.com/mohammadyazdaniz/).
Plugin code and the original icon are distributed under **GPL-3.0-or-later**;
see the complete license in `LICENSE`. The plugin is provided without warranty.

## GEHistoricalImagery

This plugin invokes **GEHistoricalImagery**, developed by **Mbucari and contributors**:

- Source: https://github.com/Mbucari/GEHistoricalImagery
- License: https://github.com/Mbucari/GEHistoricalImagery/blob/master/LICENSE.txt (GNU GPL version 3)
- Installation/releases: https://github.com/Mbucari/GEHistoricalImagery/releases
- Documentation: https://github.com/Mbucari/GEHistoricalImagery/tree/master/docs

GEHistoricalImagery provides the imagery metadata, availability, download and dump
operations. The plugin's CLI integration targets version 0.7.1. Command names and
metadata field names were checked against its help and upstream source.
GEHistoricalImagery executables and source code are not bundled in this package.
Users install the executable separately. This project does not imply endorsement
by the upstream author, QGIS, Google, Esri, or their imagery suppliers.

QGIS supplies the Python/Qt interface and GDAL bindings. These are external runtime
dependencies, not bundled libraries. Their licenses remain with their respective
projects: https://qgis.org/license/ and https://gdal.org/en/stable/license.html.

## Imagery is licensed separately

The GPL licenses software, not the imagery downloaded through it. Provider imagery
and associated metadata retain their owners' copyrights and restrictions. Keep
required source/copyright attribution, and obtain the permissions needed for your
use. No token requirement does not mean unrestricted downloading or redistribution.

- Google Earth terms: https://www.google.com/help/terms_maps-earth/
- Google Geo permissions: https://about.google/brand-resource-center/products-and-services/geo-guidelines/
- Esri Wayback terms reference: https://github.com/Esri/wayback-core#terms-and-conditions
- Example Wayback item terms (including offline tile export restrictions): https://www.arcgis.com/home/item.html?id=ea8a39aa702a48ec8972ef969b2bf3aa

Google Earth's terms prohibit mass downloads and restrict copying and redistribution.
The cited Esri Wayback item says its layer is not intended for exporting tiles for
offline use. Check the terms applicable to the exact service, imagery and use case;
a license for this plugin does not override those terms. This package contains no
provider imagery, imagery caches, credentials, or upstream executable.
