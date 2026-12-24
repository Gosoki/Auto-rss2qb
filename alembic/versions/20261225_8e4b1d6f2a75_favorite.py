"""anime.favorite / movie.favorite：用户收藏的（R48）。语义见 db.models 对应字段的注释。

只有业务表要改，role=meta 整段跳过。存量一律 0：还没人收藏过。
"""
from alembic import op
import sqlalchemy as sa

revision = '8e4b1d6f2a75'
down_revision = 'c3d5a8e10b47'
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
    for table in ("anime", "movie"):
        _add_column_if_missing(table, sa.Column("favorite", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    raise NotImplementedError("本项目不支持降级，见 alembic/README")
