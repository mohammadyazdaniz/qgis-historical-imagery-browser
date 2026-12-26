# SPDX-License-Identifier: GPL-3.0-or-later
from pathlib import Path
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QDockWidget

try:  # Qt6 (QGIS 4) moved QAction from QtWidgets to QtGui.
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction

from .widget import ImageryDock


class HistoricalImageryBrowser:
    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.dock = None

    def initGui(self):
        self.action = QAction(QIcon(str(Path(__file__).parent / "icon.png")), "Historical Imagery", self.iface.mainWindow())
        self.action.setToolTip("Browse Google Earth and Esri Wayback historical imagery")
        self.action.triggered.connect(self.open_dock)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu("Historical Imagery", self.action)

    def open_dock(self):
        if self.dock is None:
            self.dock = QDockWidget("Historical Imagery", self.iface.mainWindow())
            self.dock.setObjectName("HistoricalImageryBrowserDock")
            self.dock.setWidget(ImageryDock(self.iface, self.dock))
            self.iface.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.dock)
        self.dock.show()
        self.dock.raise_()

    def unload(self):
        if self.action is not None:
            self.iface.removePluginMenu("Historical Imagery", self.action)
            self.iface.removeToolBarIcon(self.action)
        if self.dock is not None:
            self.dock.widget().shutdown()
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
