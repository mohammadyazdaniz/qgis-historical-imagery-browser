# SPDX-License-Identifier: GPL-3.0-or-later
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.core import QgsGeometry, QgsPointXY, QgsRectangle, QgsWkbTypes
from qgis.gui import QgsMapTool, QgsRubberBand


class AreaMapTool(QgsMapTool):
    geometryReady = pyqtSignal(object)
    canceled = pyqtSignal()

    def __init__(self, canvas, rectangle=False):
        super().__init__(canvas)
        self.rectangle = rectangle
        self.points = []
        self.press_position = None
        self.band = QgsRubberBand(canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
        self.band.setColor(QColor(28, 140, 230, 70))
        self.band.setStrokeColor(QColor(28, 140, 230))
        self.band.setWidth(2)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def canvasPressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            if self.rectangle or len(self.points) < 3:
                self.canceled.emit()
            else:
                self.geometryReady.emit(self._geometry(self.points))
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        point = QgsPointXY(self.toMapCoordinates(event.originalPixelPoint()))
        if self.rectangle and self.points:
            self._finish_rectangle(point)
        else:
            self.points.append(point)
            self.press_position = event.originalPixelPoint()
            self._preview(point)

    def canvasReleaseEvent(self, event):
        if self.rectangle and self.points and event.button() == Qt.MouseButton.LeftButton and self.press_position is not None:
            if (event.originalPixelPoint() - self.press_position).manhattanLength() > 4:
                self._finish_rectangle(QgsPointXY(self.toMapCoordinates(event.originalPixelPoint())))

    def canvasMoveEvent(self, event):
        if self.points:
            self._preview(QgsPointXY(self.toMapCoordinates(event.originalPixelPoint())))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.canceled.emit()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not self.rectangle and len(self.points) >= 3:
            self.geometryReady.emit(self._geometry(self.points))
        elif event.key() in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete) and self.points:
            self.points.pop()
            self.band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
            if self.points:
                self._preview(self.points[-1])

    def _finish_rectangle(self, point):
        rectangle = QgsRectangle(self.points[0], point)
        if rectangle.width() > 0 and rectangle.height() > 0:
            self.geometryReady.emit(QgsGeometry.fromRect(rectangle))

    def _geometry(self, points):
        return QgsGeometry.fromPolygonXY([points + [points[0]]])

    def _preview(self, point):
        geometry = (QgsGeometry.fromRect(QgsRectangle(self.points[0], point)) if self.rectangle
                    else self._geometry(self.points + [point]))
        self.band.setToGeometry(geometry, None)

    def deactivate(self):
        self.band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        super().deactivate()

    def dispose(self):
        self.canvas().scene().removeItem(self.band)
