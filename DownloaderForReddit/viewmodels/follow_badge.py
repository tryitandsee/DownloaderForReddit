from functools import cache

from PyQt6.QtCore import QRect, Qt
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import (
    QApplication,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
)

# Qt does not pick up the GTK icon theme on this setup (it reports "hicolor"), so the badge
# comes from the Adwaita fallback theme, which has a symbolic star.
FOLLOWED_ICON_NAME = "starred-symbolic"
FALLBACK_THEME_NAME = "Adwaita"
BADGE_MARGIN = 6


@cache
def followed_icon() -> QIcon:
    """Badge for a User the dedicated account follows. Needs a running QApplication."""
    QIcon.setFallbackThemeName(FALLBACK_THEME_NAME)
    return QIcon.fromTheme(FOLLOWED_ICON_NAME)


class FollowBadgeDelegate(QStyledItemDelegate):
    """Draws the cell's DecorationRole icon right after the text instead of before it."""

    def paint(self, painter, option, index):
        icon = index.data(Qt.ItemDataRole.DecorationRole)
        if not isinstance(icon, QIcon) or icon.isNull():
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.icon = QIcon()
        opt.features &= ~QStyleOptionViewItem.ViewItemFeature.HasDecoration
        style = opt.widget.style() if opt.widget else QApplication.style()
        style.drawControl(
            QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget
        )
        text_rect = style.subElementRect(
            QStyle.SubElement.SE_ItemViewItemText, opt, opt.widget
        )
        size = opt.decorationSize / 2
        text_end = text_rect.left() + opt.fontMetrics.horizontalAdvance(opt.text)
        left = min(
            text_end + BADGE_MARGIN, opt.rect.right() - size.width() - BADGE_MARGIN
        )
        rect = QRect(
            left,
            opt.rect.center().y() - size.height() // 2,
            size.width(),
            size.height(),
        )
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        icon.paint(
            painter,
            rect,
            Qt.AlignmentFlag.AlignCenter,
            QIcon.Mode.Selected if selected else QIcon.Mode.Normal,
        )
