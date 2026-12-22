# SPDX-License-Identifier: GPL-3.0-or-later
__version__ = '0.5.3'


def classFactory(iface):
    from .plugin import HistoricalImageryBrowser
    return HistoricalImageryBrowser(iface)
