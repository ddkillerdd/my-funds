"""扩大报告正文容量，保留原有中文内容与索引。"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import MEDIUMTEXT, TEXT

revision = "d8e9f0a1b2c3"
down_revision = "c7d8e9f0a1b2"
branch_labels = None
depends_on = None


# 仅修改现有 MySQL 报告正文列，新库可能已经由前一迁移按当前模型建表。
def upgrade():
    bind = op.get_bind()
    if bind.dialect.name not in {"mysql", "mariadb"}:
        return
    column = next(c for c in sa.inspect(bind).get_columns("advisor_report") if c["name"] == "report_json")
    previous = column["type"]
    if column["nullable"]:
        raise RuntimeError("报告正文必须非空，停止扩容")
    if isinstance(previous, MEDIUMTEXT):
        return
    # MySQL 反射类型的字符串可能包含 COLLATE，按实际类型核验并保留原字符属性。
    if type(previous) not in (TEXT, sa.Text):
        raise RuntimeError("报告字段与预期不符，停止扩容")
    target = MEDIUMTEXT(charset=getattr(previous, "charset", None), collation=previous.collation)
    op.alter_column("advisor_report", "report_json", existing_type=previous,
                    type_=target, existing_nullable=False,
                    existing_comment=column.get("comment"))


# 缩列可能截断已发布报告，回退应用时保留扩容列。
def downgrade():
    raise RuntimeError("不自动缩减报告容量，请保留扩容列并按运维手册回退应用")
