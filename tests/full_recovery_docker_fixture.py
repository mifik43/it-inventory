"""Populate a disposable CI application with real file/key-linked rows.

Never run on deployment. The exact throwaway CI SECRET_KEY and explicit
opt-in are both required before the application is imported.
"""
import base64
import hashlib
import os
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey


def main():
    if (os.getenv('FULL_RECOVERY_FIXTURE') != '1'
            or os.getenv('SECRET_KEY') != 'ci-docker-only-not-for-deployment'
            or os.getenv('POSTGRES_DB', 'it_inventory') != 'it_inventory'
            or os.getenv('POSTGRES_HOST', 'localhost') not in ('postgres', '127.0.0.1', 'localhost')):
        raise RuntimeError('Fixture is limited to disposable CI or local synthetic PostgreSQL')
    from app import app
    from models import (Article, ArticleScreenshot, Document, DocumentVersion, Organization,
                        PasswordAttachment, PasswordEntry, PasswordFolder, User, db)
    from templates.chat.chat_models import ChatIdentity
    from templates.chat.delivery import key_vault
    from templates.password_manager.attachment_crypto import persist_attachment
    from templates.password_manager.crypto import encrypt_password
    from werkzeug.security import generate_password_hash

    with app.app_context():
        org = Organization(name='CI full recovery fixture')
        user = User(username='ci_full_recovery_fixture', password_hash=generate_password_hash('fixture login disabled'),
                    is_active=False, organization=org)
        db.session.add_all([org, user])
        db.session.flush()
        document = Document(title='CI private document', organization_id=org.id, author_id=user.id)
        folder = PasswordFolder(name='CI recovery folder', organization_id=org.id)
        article = Article(title='CI recovery article', content='Synthetic only', organization_id=org.id, author_id=user.id)
        db.session.add_all([document, folder, article])
        db.session.flush()
        doc_bytes = b'CI private document - synthetic only'
        path = Path(app.instance_path) / 'documents' / 'ci-recovery-fixture.txt'
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.write_bytes(doc_bytes)
        version = DocumentVersion(document_id=document.id, filename='fixture.txt', filepath='documents/ci-recovery-fixture.txt',
                                  filesize=len(doc_bytes), uploaded_by=user.id)
        entry = PasswordEntry(folder_id=folder.id, name='CI fixture', password_encrypted=encrypt_password('ci-synthetic-password'),
                              created_by=user.id)
        db.session.add_all([version, entry])
        db.session.flush()
        document.current_version_id = version.id
        vault_bytes = b'CI private encrypted attachment'
        vault_filename = 'ci-recovery-fixture.vault'
        persist_attachment(vault_filename, vault_bytes)
        db.session.add(PasswordAttachment(entry_id=entry.id, filename='fixture.txt', file_path=vault_filename,
                                          file_size=len(vault_bytes)))
        # Screenshot bytes serve only as an archive/file reference canary,
        # not as a real image or media parser fixture.
        screenshot = b'CI screenshot canary'
        photo = Path(app.static_folder) / 'uploads/screenshots/ci-recovery-fixture.jpg'
        photo.parent.mkdir(parents=True, exist_ok=True)
        photo.write_bytes(screenshot)
        db.session.add(ArticleScreenshot(article_id=article.id, filename=photo.name, original_filename='fixture.jpg',
                                         file_size=len(screenshot)))
        private = X25519PrivateKey.generate()
        public = base64.b64encode(private.public_key().public_bytes_raw()).decode()
        db.session.add(ChatIdentity(user_id=user.id, public_key=public,
                                    fingerprint=hashlib.sha256(public.encode()).hexdigest(),
                                    private_key_encrypted=key_vault().encrypt(base64.b64encode(private.private_bytes_raw())).decode()))
        db.session.commit()


if __name__ == '__main__':
    main()
