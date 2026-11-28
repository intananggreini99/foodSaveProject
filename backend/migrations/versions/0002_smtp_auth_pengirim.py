"""Email laporan lewat SMTP AUTH: akun SMTP per user dan alamat pengirim pada antrean."""
from alembic import op
import sqlalchemy as sa

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('user_smtp_accounts',
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('host', sa.String(length=253), nullable=False),
    sa.Column('port', sa.Integer(), nullable=False),
    sa.Column('security', sa.String(length=10), nullable=False),
    sa.Column('username', sa.String(length=254), nullable=False),
    sa.Column('password_encrypted', sa.Text(), nullable=False),
    sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error', sa.String(length=500), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('restaurant_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("security IN ('starttls','ssl','none')", name=op.f('ck_user_smtp_accounts_security')),
    sa.CheckConstraint('port BETWEEN 1 AND 65535', name=op.f('ck_user_smtp_accounts_port')),
    sa.ForeignKeyConstraint(['restaurant_id', 'user_id'], ['operational.users.restaurant_id', 'operational.users.id'], name=op.f('fk_user_smtp_accounts_restaurant_id_user_id_users'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['restaurant_id'], ['operational.restaurants.id'], name=op.f('fk_user_smtp_accounts_restaurant_id_restaurants'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_user_smtp_accounts')),
    sa.UniqueConstraint('user_id', name=op.f('uq_user_smtp_accounts_user_id')),
    schema='operational'
    )
    op.create_index(op.f('ix_user_smtp_accounts_restaurant_id'), 'user_smtp_accounts', ['restaurant_id'], unique=False, schema='operational')
    op.add_column('email_deliveries', sa.Column('sender_email', sa.String(length=254), nullable=True), schema='operational')
    op.drop_constraint(op.f('ck_email_deliveries_status'), 'email_deliveries', schema='operational', type_='check')
    op.create_check_constraint(op.f('ck_email_deliveries_status'), 'email_deliveries', "status IN ('pending','sent','failed') AND transport IN ('mailpit','smtp')", schema='operational')


def downgrade():
    op.execute("DELETE FROM operational.email_attempts WHERE email_delivery_id IN (SELECT id FROM operational.email_deliveries WHERE transport = 'smtp')")
    op.execute("DELETE FROM operational.email_deliveries WHERE transport = 'smtp'")
    op.drop_constraint(op.f('ck_email_deliveries_status'), 'email_deliveries', schema='operational', type_='check')
    op.create_check_constraint(op.f('ck_email_deliveries_status'), 'email_deliveries', "status IN ('pending','sent','failed') AND transport = 'mailpit'", schema='operational')
    op.drop_column('email_deliveries', 'sender_email', schema='operational')
    op.drop_index(op.f('ix_user_smtp_accounts_restaurant_id'), table_name='user_smtp_accounts', schema='operational')
    op.drop_table('user_smtp_accounts', schema='operational')
