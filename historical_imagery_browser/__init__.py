# SPDX-License-Identifier: GPL-3.0-or-later
__version__ = '0.4.2'


def classFactory(iface):
    from .plugin import HistoricalImageryBrowser
    return HistoricalImageryBrowser(iface)
