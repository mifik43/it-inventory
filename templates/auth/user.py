
import os
from templates.base.db import Base, get_db_engine
from templates.roles.permissions import Role, init_default_roles, find_role_by_name

from sqlalchemy import String, select, Table, Column, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.orm import Session

from werkzeug.security import generate_password_hash, check_password_hash

user_roles_table = Table(
    "user_roles",
    Base.metadata,
    Column("user_id", ForeignKey("users.id")),
    Column("role_id", ForeignKey("roles.id")),
)

class User(Base):
    # имя колонки: Mapped[тип данных] = mapped_column(настройки колонки)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(), unique=True, nullable=False)
    password: Mapped[str] = mapped_column(String(), nullable=False)

    roles:Mapped[list[Role]] = relationship(secondary=user_roles_table, lazy="joined")

    def update_password(self, new_password:str):
        self.password = generate_password_hash(new_password)
    
    def verify_password(self, password:str):
        return check_password_hash(self.password, password)
    
    def get_effective_permissions(self):
        return Role.get_effective_permissions(self.roles)




def find_user_by_name(user_name:str, session:Session = None):

    if session is None:
        with Session(get_db_engine()) as session:
            return session.scalar(select(User).where(User.name == user_name))

    return session.scalar(select(User).where(User.name == user_name))

def find_user_by_id(user_id, session:Session = None):

    if session is None:
        with Session(get_db_engine()) as session:
            return session.scalar(select(User).where(User.id == int(user_id)))

    return session.scalar(select(User).where(User.id == int(user_id)))

def safe_new_user(user_name:str, user_pass:str, session:Session):
    print(f"Сохраняем нового пользователя '{user_name}'")
    password_hash = generate_password_hash(user_pass)
    user = User(name=user_name, password = password_hash)
    session.add(user)


def init_default_admin():
    init_default_roles()
    with Session(get_db_engine()) as session:
        user = find_user_by_name("admin", session)
        if user is not None:
            print("Админ по умолчанию найден")
            return
        
        initial_password = os.environ.get("INITIAL_ADMIN_PASSWORD")
        if not initial_password or len(initial_password) < 16:
            raise RuntimeError("Set INITIAL_ADMIN_PASSWORD (at least 16 characters) outside Git before initial admin bootstrap.")
        safe_new_user(user_name="admin", user_pass=initial_password, session=session)
        session.flush()

        user = find_user_by_name("admin", session=session)
        role = find_role_by_name("SuperAdmin", session=session)

        user.roles.append(role)

        session.commit()