"""Short-lived mailbox for an encrypted transfer between two logged-in browsers."""

import hashlib
import secrets
import time

from flask import abort, jsonify, request
from templates.base.database_helper import db
from templates.base.requirements import get_current_user
from .chat_models import ChatIdentity
from .delivery import valid64


class ChatPairing(db.Model):
    __tablename__ = "chat_device_pairing"
    id = db.Column(db.String(32), primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    public_key = db.Column(db.String(44), nullable=False)
    claim_hash = db.Column(db.String(64), nullable=False)
    expires = db.Column(db.BigInteger, nullable=False, index=True)
    envelope = db.Column(db.String(108))  # 32 bytes + crypto_box_SEALBYTES


def register_pairing(bp):
    @bp.post("/api/pairing")
    def request_pairing():
        uid = get_current_user().id
        key = request.json.get("public_key")
        if not valid64(key, 32, 32):
            abort(400)
        # Serialize concurrent requests for one account, including the pending limit.
        identity = ChatIdentity.query.filter_by(user_id=uid).with_for_update().first()
        if not identity or identity.public_key == key:
            abort(409)
        now = int(time.time())
        ChatPairing.query.filter(ChatPairing.expires <= now).delete(
            synchronize_session=False
        )
        if ChatPairing.query.filter_by(user_id=uid).count() >= 3:
            return jsonify(error="Уже есть три запроса. Подождите до пяти минут."), 429
        claim = secrets.token_urlsafe(32)
        row = ChatPairing(
            id=secrets.token_hex(16),
            user_id=uid,
            public_key=key,
            claim_hash=hashlib.sha256(claim.encode()).hexdigest(),
            expires=now + 300,
        )
        db.session.add(row)
        db.session.commit()
        return jsonify(id=row.id, expires=row.expires, claim=claim), 201

    @bp.get("/api/pairing")
    def pending_pairings():
        rows = (
            ChatPairing.query.filter_by(user_id=get_current_user().id, envelope=None)
            .filter(ChatPairing.expires > int(time.time()))
            .all()
        )
        return jsonify([dict(id=r.id, public_key=r.public_key) for r in rows])

    def locked(pid):
        row = (
            ChatPairing.query.filter_by(id=pid, user_id=get_current_user().id)
            .with_for_update()
            .first()
        )
        if not row or row.expires <= int(time.time()):
            abort(404)
        return row

    @bp.post("/api/pairing/<pid>/approve")
    def approve(pid):
        row = locked(pid)
        if row.envelope is not None:
            abort(409)
        envelope = request.json.get("envelope")
        if not valid64(envelope, 80, 80):
            abort(400)
        row.envelope = envelope
        db.session.commit()
        return jsonify(ok=True)

    @bp.post("/api/pairing/<pid>/receive")
    def receive(pid):
        row = locked(pid)
        claim = request.json.get("claim")
        if (
            not isinstance(claim, str)
            or len(claim) != 43
            or not secrets.compare_digest(
                hashlib.sha256(claim.encode()).hexdigest(), row.claim_hash
            )
        ):
            abort(403)
        # Retryable until the browser has durably saved and acknowledged the key.
        return jsonify(envelope=row.envelope)

    @bp.delete("/api/pairing/<pid>")
    def cancel_or_finish(pid):
        row = locked(pid)
        db.session.delete(row)
        db.session.commit()
        return jsonify(ok=True)
