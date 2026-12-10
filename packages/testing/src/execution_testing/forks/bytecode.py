"""Helpers to load predeploy contract data bundled as package data."""

import pkgutil


def load_contract_resource(module_name: str, filename: str) -> bytes:
    """
    Load a predeploy contract file bundled as package data.

    `module_name` is the importing module's `__name__`; the file is read
    from a `contracts/<filename>` resource located alongside that module.
    """
    resource = f"contracts/{filename}"
    data = pkgutil.get_data(module_name, resource)
    if data is None:
        raise FileNotFoundError(
            f"Unable to read `{resource}` from `{module_name}`"
        )
    return data


def load_contract_bytecode(module_name: str, filename: str) -> bytes:
    """
    Load predeploy contract bytecode bundled as package data.

    `module_name` is the importing module's `__name__`; the bytecode is read
    from a `contracts/<filename>` resource located alongside that module.
    """
    return load_contract_resource(module_name, filename)
