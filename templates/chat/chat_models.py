from datetime import datetime
from templates.base.database_helper import db


class ChatIdentity(db.Model):
    __tablename__ = 'chat_identity'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, unique=True)
    public_key = db.Column(db.Text, nullable=False)
    private_key_encrypted = db.Column(db.Text, nullable=True)
    fingerprint = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref='chat_identity')


class DoubleRatchetSession(db.Model):
    __tablename__ = 'double_ratchet_session'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    peer_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    state_json = db.Column(db.Text, nullable=False)
    last_message_counter = db.Column(db.Integer, default=0)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('user_id', 'peer_id', name='uq_ratchet_pair'),
    )


class ChatRoom(db.Model):
    __tablename__ = 'chat_room'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id'), nullable=False)
    is_group = db.Column(db.Boolean, default=False)
    is_private = db.Column(db.Boolean, default=False, nullable=False)
    is_broadcast = db.Column(db.Boolean, default=False, nullable=False)
    cover_image = db.Column(db.LargeBinary, nullable=True)
    cover_mime = db.Column(db.String(40), nullable=True)
    community_id = db.Column(db.Integer, db.ForeignKey('chat_community.id', ondelete='SET NULL'), nullable=True, index=True)
    creator_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    saved_owner_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    organization = db.relationship('Organization')
    creator = db.relationship('User', foreign_keys=[creator_id])
    community = db.relationship('ChatCommunity', backref='rooms')
    __table_args__ = (
        db.Index('uq_chat_room_saved_owner', 'saved_owner_id', unique=True),
        db.CheckConstraint('saved_owner_id IS NULL OR (saved_owner_id = creator_id AND is_private IS TRUE AND is_group IS FALSE AND is_broadcast IS FALSE AND community_id IS NULL)', name='ck_chat_room_saved_private'),
    )


class ChatCommunity(db.Model):
    __tablename__ = 'chat_community'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id'), nullable=False)
    creator_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    is_private = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class ChatCommunityMember(db.Model):
    __tablename__ = 'chat_community_member'
    id = db.Column(db.Integer, primary_key=True)
    community_id = db.Column(db.Integer, db.ForeignKey('chat_community.id', ondelete='CASCADE'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='member')
    __table_args__ = (db.UniqueConstraint('community_id', 'user_id', name='uq_community_member'),)


class ChatRoomMember(db.Model):
    __tablename__ = 'chat_room_member'
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('chat_room.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    role = db.Column(db.String(20), default='member')
    joined_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('room_id', 'user_id', name='uq_room_member'),
    )


class ChatRoomPreference(db.Model):
    """Private, per-account organization of the chat list."""
    __tablename__ = 'chat_room_preference'
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('chat_room.id', ondelete='CASCADE'),
                        primary_key=True, index=True)
    state = db.Column(db.String(10), nullable=False, default='normal')
    push_muted = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (
        db.CheckConstraint("state IN ('normal', 'pinned', 'archived')", name='ck_chat_room_preference_state'),
    )


class ChatFolder(db.Model):
    """Private, user-owned chat organization; never changes room membership."""
    __tablename__ = 'chat_folder'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    name = db.Column(db.String(40), nullable=False)
    name_key = db.Column(db.String(120), nullable=False)
    revision = db.Column(db.Integer, nullable=False, default=1, server_default='1')
    __table_args__ = (
        db.UniqueConstraint('user_id', 'name_key', name='uq_chat_folder_name'),
        db.CheckConstraint('revision > 0', name='ck_chat_folder_revision'),
    )


class ChatFolderRoom(db.Model):
    __tablename__ = 'chat_folder_room'
    folder_id = db.Column(db.Integer, db.ForeignKey('chat_folder.id', ondelete='CASCADE'), primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('chat_room.id', ondelete='CASCADE'), primary_key=True, index=True)


class ChatPushSubscription(db.Model):
    """One explicit, expiring opt-in per signed-in browser session."""
    __tablename__ = 'chat_push_subscription'
    endpoint_hash = db.Column(db.String(64), primary_key=True)
    session_hash = db.Column(db.String(64), nullable=False, unique=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    credential_stamp = db.Column(db.String(64), nullable=False)
    endpoint = db.Column(db.Text, nullable=False)
    p256dh = db.Column(db.String(100), nullable=False)
    auth = db.Column(db.String(32), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)


class ChatReadCursor(db.Model):
    __tablename__ = 'chat_read_cursor'
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('chat_room.id', ondelete='CASCADE'), primary_key=True)
    message_id = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class GroupSenderKey(db.Model):
    __tablename__ = 'group_sender_key'
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('chat_room.id'), nullable=False)
    sender_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    version = db.Column(db.Integer, default=1, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('room_id', 'sender_id', 'version', name='uq_sender_key_version'),
    )


class GroupSenderKeyEnvelope(db.Model):
    __tablename__ = 'group_sender_key_envelope'
    id = db.Column(db.Integer, primary_key=True)
    sender_key_id = db.Column(db.Integer, db.ForeignKey('group_sender_key.id'), nullable=False)
    recipient_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    wrapped_payload = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('sender_key_id', 'recipient_id', name='uq_envelope_recipient'),
    )


class ChatMessage(db.Model):
    __tablename__ = 'chat_message'
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('chat_room.id'), nullable=False, index=True)
    sender_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    ciphertext = db.Column(db.Text, nullable=False)
    message_type = db.Column(db.String(20), default='text')
    counter = db.Column(db.Integer, nullable=False)
    key_version = db.Column(db.Integer, default=0)
    edited_at = db.Column(db.DateTime, nullable=True)
    poll_closed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    sender = db.relationship('User')

    __table_args__ = (
        # replay-защита на уровне БД: один counter — одно сообщение
        db.UniqueConstraint('room_id', 'sender_id', 'counter',
                            name='uq_message_counter'),
    )


class ChatAttachment(db.Model):
    __tablename__ = 'chat_attachment'
    id = db.Column(db.String(32), primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('chat_room.id', ondelete='CASCADE'), nullable=False, index=True)
    sender_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    message_id = db.Column(db.Integer, db.ForeignKey('chat_message.id', ondelete='CASCADE'), nullable=True, unique=True)
    chunk_count = db.Column(db.Integer, nullable=False)
    size_bytes = db.Column(db.BigInteger, nullable=False)
    uploaded_chunks = db.Column(db.Integer, nullable=False, default=0)
    complete = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class ChatAttachmentChunk(db.Model):
    __tablename__ = 'chat_attachment_chunk'
    attachment_id = db.Column(db.String(32), db.ForeignKey('chat_attachment.id', ondelete='CASCADE'), primary_key=True)
    chunk_index = db.Column(db.Integer, primary_key=True)
    ciphertext = db.Column(db.LargeBinary, nullable=False)


class FavoriteMessage(db.Model):
    __tablename__ = 'chat_favorite'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    message_id = db.Column(db.Integer, db.ForeignKey('chat_message.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    message = db.relationship('ChatMessage')

    __table_args__ = (
        db.UniqueConstraint('user_id', 'message_id', name='uq_favorite_pair'),
    )


class ChatReaction(db.Model):
    __tablename__ = 'chat_reaction'
    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey('chat_message.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    emoji = db.Column(db.String(16), nullable=False)
    __table_args__ = (db.UniqueConstraint('message_id', 'user_id', 'emoji', name='uq_chat_reaction_user'),)


class ChatPollVote(db.Model):
    __tablename__ = 'chat_poll_vote'
    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey('chat_message.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    option_id = db.Column(db.String(32), nullable=False)
    __table_args__ = (db.UniqueConstraint('message_id', 'user_id', 'option_id', name='uq_chat_poll_user_option'),)


class PinnedMessage(db.Model):
    __tablename__ = 'chat_pinned_message'
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('chat_room.id', ondelete='CASCADE'), nullable=False, index=True)
    message_id = db.Column(db.Integer, db.ForeignKey('chat_message.id', ondelete='CASCADE'), nullable=False)
    pinned_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint('room_id', 'message_id', name='uq_room_pinned_message'),)


class Contact(db.Model):
    __tablename__ = 'chat_contact'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    contact_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    nickname = db.Column(db.String(120), nullable=True)
    is_blocked = db.Column(db.Boolean, nullable=False, default=False)

    __table_args__ = (
        db.UniqueConstraint('user_id', 'contact_id', name='uq_contact_pair'),
    )


class ChatDraft(db.Model):
    """Private, client-encrypted draft with a revisioned tombstone."""
    __tablename__ = 'chat_draft'
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('chat_room.id', ondelete='CASCADE'), primary_key=True, index=True)
    revision = db.Column(db.BigInteger, nullable=False, default=1)
    ciphertext = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    __table_args__ = (
        db.CheckConstraint('revision > 0 AND revision <= 9007199254740991', name='ck_chat_draft_revision'),
        db.CheckConstraint('ciphertext IS NULL OR length(ciphertext) <= 66668', name='ck_chat_draft_size'),
    )
