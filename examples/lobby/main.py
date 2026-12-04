from http import HTTPStatus
from itertools import count
from typing import Annotated

from msgspec import Meta, Struct

from rapis import App, HTTPError, MsgSpecParser, Router


class CreateRoom(Struct, forbid_unknown_fields=True):
    name: Annotated[str, Meta(min_length=1, max_length=40)]
    host: Annotated[str, Meta(min_length=1, max_length=24)]
    capacity: Annotated[int, Meta(ge=2, le=16)] = 4


class Room(Struct, frozen=True, omit_defaults=True):
    id: int
    name: str
    capacity: int
    members: tuple[str, ...] | None = None


def create_app() -> App:
    router = Router(prefix="/rooms")
    router.parser = MsgSpecParser()
    rooms: dict[int, Room] = {}
    room_ids = count(1)

    @router.post("", status=HTTPStatus.CREATED)
    @MsgSpecParser("body")
    async def create_room(data: CreateRoom) -> Room:
        room = Room(next(room_ids), data.name, data.capacity, (data.host,))
        rooms[room.id] = room
        return room

    @router.get("/{room_id}")
    async def get_room(room_id: int, include_members: bool = False) -> Room:
        room = rooms.get(room_id)
        if room is None:
            raise HTTPError(HTTPStatus.NOT_FOUND, "Room not found")
        if include_members:
            return room
        return Room(room.id, room.name, room.capacity)

    return App(router)


app = create_app()
