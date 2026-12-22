"""anime.ep_start：bgm 记的本季第一集的集号；animetorrent.foreign_auto：『不属于本季』是后台自动标的（R44）。
语义见 db.models 对应字段的注释。

只有业务表要改，role=meta 整段跳过。ep_start 可空、不回填：存量番由后台巡检逐部向 bgm 补问
（core.anime.fill_main_eps）。foreign_auto 存量一律 0：升级前的标记都是用户点出来的。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = '5b1f7c0d9e36'
down_revision = '41998a08995d'
branch_labels = None
depends_on = None


def _role() -> str:
    from alembic import context
    return context.get_x_argument(as_dictionary=True).get("role", "data")


def _add_column_if_missing(table: str, col: sa.Column) -> None:
    """加列，已存在就跳过（必须幂等，理由详见 c7e1a93b4d02 的同名函数）。"""
    from alembic import context
    if context.is_offline_mode():
        op.add_column(table, col)
        return
    have = {c["name"] for c in sa.inspect(context.get_bind()).get_columns(table)}
    if col.name in have:
        return
    op.add_column(table, col)


def upgrade() -> None:
    if _role() != "data":
        return
    _add_column_if_missing("anime", sa.Column("ep_start", sa.BigInteger().with_variant(mysql.BIGINT(), "mysql"), nullable=True))
    _add_column_if_missing("animetorrent", sa.Column("foreign_auto", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    raise NotImplementedError("本项目不支持降级，见 alembic/README")
