from __future__ import annotations

import hikari


def to_snowflake(value: object, name: str) -> hikari.Snowflake:
    """
    Get the ID from an ID or a `hikari` object.

    Parameters
    ----------
    value : object
        The ID, or an object that has one, like a guild or channel.
    name : str
        The name of this value in a generated exception, if an issue occurs.

    Returns
    -------
    hikari.Snowflake
        The ID.

    Raises
    ------
    TypeError
        If the provided value isn't an ID or a `hikari` object.
    """

    if isinstance(value, (int, hikari.Unique)):
        return hikari.Snowflake(value)

    error: str = f"Provided {name} must be `int` or a `hikari` object, not `{type(value).__name__}`"
    raise TypeError(error)

def verify_type(obj: object, _type: type, name: str) -> None:
    """
    Verify that the provided object is an instance of the type.

    Parameters
    ----------
    obj : object
        The object instance to check the type.
    _type : type
        The object type to check for.
    name : str
        The name of this object in a generated exception, if an issue occurs.

    Raises
    ------
    TypeError
        If the provided object is not an instance of the type.
    """

    if isinstance(obj, _type):
        return

    error: str = f"Provided {name} must be `{_type.__name__}`"
    raise TypeError(error)
