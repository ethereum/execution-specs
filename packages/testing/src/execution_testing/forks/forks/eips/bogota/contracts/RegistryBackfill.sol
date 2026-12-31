// SPDX-License-Identifier: CC0-1.0
pragma solidity 0.8.34;

interface IBackfillRegistry {
    function setValue(bytes32 key, bytes32 value) external;
}

/// @dev The fork allocation initializes registry, root and batchCount.
/// The snapshot orders all entries and pads the leaf level with zero hashes.
contract RegistryBackfill {
    address private constant SYSTEM = 0xffffFFFfFFffffffffffffffFfFFFfffFFFfFFfE;
    bytes32 private constant VALIDATOR = keccak256("PQ validator key occupancy v1");
    bytes32 private constant BUILDER = keccak256("PQ builder key occupancy v1");
    uint256 private constant ENTRY_SIZE = 41;
    uint256 private constant BATCH_SIZE = 1024;

    IBackfillRegistry public registry;
    bytes32 public root;
    uint64 public batchCount;
    uint256 public nextBatch;

    function migrate(bytes calldata entries, bytes32[] calldata proof) external {
        require(msg.sender == SYSTEM);
        uint256 index = nextBatch;
        require(index < batchCount);
        require(entries.length != 0 && entries.length % ENTRY_SIZE == 0);
        require(entries.length <= BATCH_SIZE * ENTRY_SIZE);
        if (index + 1 < batchCount) {
            require(entries.length == BATCH_SIZE * ENTRY_SIZE);
        }

        bytes32 node = keccak256(abi.encodePacked(bytes1(0x00), uint64(index), entries));
        uint256 width = batchCount;
        uint256 path = index;
        uint256 level;
        while (width > 1) {
            require(level < proof.length);
            bytes32 sibling = proof[level++];
            node = (path & 1) == 0
                ? keccak256(abi.encodePacked(bytes1(0x01), node, sibling))
                : keccak256(abi.encodePacked(bytes1(0x01), sibling, node));
            path >>= 1;
            width = (width + 1) / 2;
        }
        require(level == proof.length && node == root);

        for (uint256 offset; offset < entries.length; offset += ENTRY_SIZE) {
            uint8 role = uint8(entries[offset]);
            require(role <= 1);
            bytes32 key = keccak256(
                abi.encodePacked(
                    role == 0 ? VALIDATOR : BUILDER,
                    entries[offset + 1:offset + ENTRY_SIZE]
                )
            );
            registry.setValue(key, bytes32(uint256(1)));
        }
        nextBatch = index + 1;
    }
}
