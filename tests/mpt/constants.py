"""
Mined keys that force Merkle Patricia Trie shapes, and the code they use.

Storage slots are hashed as 32-byte big-endian indices, addresses as
20-byte big-endian integers, CREATE2 salts through the deterministic
factory with `DELETE_INITCODE` unless stated. Every value is the first
hit of a brute-force search over consecutive integers; each comment
states the search rule precisely enough to reproduce the value with a
few lines of Python. Nothing here is recomputed at fill time: the tests
that use a group assert the shape it is meant to produce against the
reference `patricialize`, so a wrong value fails the fill.

"Share exactly n nibbles" means the keccak256 hashes agree on their first
n hex digits and differ on digit n. Searches start at 1 (slots), 0x10000
(addresses, above the precompile range) or 0 (salts) unless stated.
"""

from typing import Final

from execution_testing import Op

# Wei per Gwei, the unit of withdrawal amounts.
GWEI: Final = 10**9

# Stores `calldata[32:64]` at slot `calldata[0:32]`.
SLOT_WRITER: Final = (
    Op.SSTORE(Op.CALLDATALOAD(0), Op.CALLDATALOAD(32)) + Op.STOP
)

# Init code the account deletion tests CREATE2 through the deterministic
# factory. The beneficiary is `ORIGIN`, not the contract itself: the
# balance has to leave for the account to be removed (EIP-8246).
DELETE_INITCODE: Final = bytes(Op.SELFDESTRUCT(Op.ORIGIN))

# --- storage slots ------------------------------------------------------

# An arbitrary slot: single-leaf inserts, updates and deletes.
SINGLE_SLOT: Final = 1

# Lowest pair sharing exactly 4 nibbles: ext(4) -> branch -> 2 leaves.
TWO_SLOTS_EXT4: Final = (325, 370)

# First 4-nibble prefix reached by 16 slots with 16 distinct 5th nibbles,
# ordered by that nibble 0x0..0xf: a full 16-child branch at depth 4.
SIXTEEN_SLOTS_BRANCH4: Final = (
    112364,
    21828,
    13771,
    663311,
    538859,
    613318,
    472265,
    440100,
    195383,
    604163,
    187508,
    428313,
    205780,
    31044,
    192412,
    477936,
)

# (l1, l2, l3): l1/l2 are the lowest pair sharing exactly 5 nibbles; l3 is
# the smallest other slot sharing exactly 2 with them. Trie: ext(2) ->
# branch@2 -> {l3, ext(2) -> branch@5 -> {l1, l2}}.
EXT_MERGE_TRIO: Final = (663, 800, 84)

# (a, b, c): a/b are the lowest pair sharing exactly 3 nibbles; c is the
# smallest other slot sharing exactly 2 with them. Trie: ext(2) ->
# branch@2 -> {c, branch@3 -> {a, b}} with no extension between branches.
BRANCH_SURVIVOR_TRIO: Final = (82, 125, 615)

# SINGLE_SLOT and the smallest slot sharing exactly 0 nibbles with it: a
# root branch with two leaves.
ROOT_PAIR: Final = (SINGLE_SLOT, 2)

# Smallest slot per first nibble 0x0..0xf, ordered by that nibble: a root
# branch with all 16 children.
ROOT_SIXTEEN: Final = (5, 16, 93, 17, 2, 21, 9, 36, 4, 25, 7, 1, 3, 12, 40, 6)

# Lowest pair sharing exactly 8 nibbles: 55 remaining nibbles, so a leaf
# with a single-byte value is 31 bytes (embedded); a 2-byte value makes it
# 33 bytes (hashed).
EMBEDDED_LEAF_PAIR: Final = (40364, 105566)

# Lowest pair sharing exactly 7 nibbles: 56 remaining nibbles, so the same
# single-byte value gives exactly 32 bytes, the first hashed size.
HASHED_LEAF_PAIR: Final = (21471, 23527)

# Smallest slot > 1 sharing exactly 1 nibble with SINGLE_SLOT; with it,
# {SINGLE_SLOT, sibling} is ext(1) -> branch@1 -> 2 leaves.
SINGLE_SLOT_SIBLING_DEPTH1: Final = 14

# Smallest slot > 1 sharing exactly 2 nibbles with SINGLE_SLOT (and hence
# exactly 1 with SINGLE_SLOT_SIBLING_DEPTH1).
SINGLE_SLOT_SIBLING_DEPTH2: Final = 24

# Smallest slot outside TWO_SLOTS_EXT4 sharing exactly 1 nibble with both.
TWO_SLOTS_EXT4_SIBLING_DEPTH1: Final = 40

# Smallest slot outside EXT_MERGE_TRIO sharing exactly 3 nibbles with its
# l1 and l2 (and hence 2 with l3).
EXT_MERGE_TRIO_SIBLING_DEPTH3: Final = 16294

# Smallest slot outside EMBEDDED_LEAF_PAIR sharing exactly 4 nibbles with
# both: ext(4) -> branch@4 -> {sibling, ext(3) -> branch@8 -> pair}.
EMBEDDED_LEAF_PAIR_SIBLING_DEPTH4: Final = 102457

# Smallest slots outside TWO_SLOTS_EXT4 sharing exactly 2 and exactly 3
# nibbles with both: split a committed extension in the middle or at its
# last nibble.
TWO_SLOTS_EXT4_SIBLING_DEPTH2: Final = 1326
TWO_SLOTS_EXT4_SIBLING_DEPTH3: Final = 549

# Smallest slot outside TWO_SLOTS_EXT4 sharing exactly 4 nibbles with both:
# a different second child for branch@4 once one of the pair is gone.
TWO_SLOTS_EXT4_SIBLING_DEPTH4: Final = 138275

# Lowest pair sharing exactly 10 nibbles: 53 remaining nibbles, so a leaf
# with a single-byte value is 30 bytes and a 2-byte value gives exactly
# 32, the first hashed size, from the value side.
VALUE_BOUNDARY_PAIR: Final = (247476, 515151)

# (x, y, s): x/y share exactly 9 nibbles, s exactly 8 with both, found by
# scanning for the first 8-nibble bucket holding such a triple. Every leaf
# is 31 bytes with a single-byte value: x/y have 54 remaining nibbles
# (even, 28-byte compact path), s has 55 (odd, also 28 bytes).
INLINE_TRIO: Final = (175378, 2311414, 458416)

# Prefixes 20, 2f5, 2f6, 30c63 (x2), 30c60, 30c7; the sibling 300 sorts
# between the subtree under 2f and the committed branches under 30c, and
# splits the extension above them. Trie: branch@0 -> {2: branch@1 ->
# {leaf, branch@2}, 3: ext(2) -> branch@3 -> {branch@4 -> {..}, leaf}}.
# Rule, for first nibbles n and n + 1 and nibbles q > 0, r and v: the
# smallest slot under n0; the smallest under nf, and the smallest under nf
# with another third nibble; a pair under (n+1)0qrv differing at the
# sixth nibble; the smallest under (n+1)0qrw with w = 0 (1 when v = 0),
# under (n+1)0q(r+1) and, the sibling, under (n+1)00. n, q, r, v
# and the pair minimise the largest slot.
EXT_ABOVE_DEEP_BRANCH: Final = (485, 243, 304, 9857, 33603, 27818, 3070)
EXT_ABOVE_DEEP_BRANCH_SIBLING_DEPTH2: Final = 2620

# Smallest slot under 30c with a fourth nibble below 6: with
# EXT_ABOVE_DEEP_BRANCH it becomes branch@3's first child, before the deep
# branch, and the extension above stays whole.
EXT_ABOVE_DEEP_BRANCH_SIBLING_DEPTH3: Final = 37584

# Prefixes 80, 8f6, 8ff9, 8ff2, 900a3 (x2), 900a0, 900b; the sibling 9000
# sorts between the subtree under 8ff and the committed branches under
# 900a. Trie: branch@0 -> {8: branch@1 -> {leaf, branch@2 -> {leaf,
# branch@3}}, 9: ext(2) -> branch@3 -> {branch@4 -> {..}, leaf}}.
# Rule, for first nibbles n and n + 1 and nibbles x > 0 and y: the
# smallest slot under n0; the smallest under nf whose third nibble is not
# f; the lowest pair under nff differing at the fourth nibble; the lowest
# pair under (n+1)00xy differing at the sixth nibble; the smallest under
# (n+1)00xz with z = 0 (1 when y = 0); the smallest under (n+1)00(x+1)
# and, the sibling, under (n+1)000. n, x and y minimise the largest slot.
TWO_NIBBLE_CARRY: Final = (360, 112, 101, 3422, 89029, 92837, 63882, 1669)
TWO_NIBBLE_CARRY_SIBLING_DEPTH3: Final = 14450

# The 192 smallest slots whose hash starts with 00: one depth-2 subtree.
# fmt: off
SLOTS_UNDER_00: Final = (
    480, 581, 732, 746, 797, 891, 1010, 1124, 1787, 1803,
    2090, 2245, 2565, 2587, 2663, 2741, 2767, 2830, 2995, 3065,
    4088, 4365, 4373, 4582, 4601, 4775, 5109, 5123, 5814, 5918,
    6096, 6257, 6509, 7033, 8009, 8751, 8788, 8836, 8899, 8922,
    9141, 9161, 9568, 10137, 10568, 11132, 11151, 11168, 11367, 11544,
    11617, 11788, 12482, 12621, 12741, 12881, 13431, 13841, 14570, 15251,
    15328, 15365, 15381, 15637, 16605, 16716, 17145, 17667, 17758, 18656,
    19171, 19606, 19628, 20026, 20842, 21218, 21357, 21369, 21587, 21622,
    22139, 22372, 22951, 23280, 23297, 23979, 24152, 24201, 24516, 24861,
    25012, 25140, 25533, 26118, 26622, 26950, 27213, 27453, 28019, 28229,
    28356, 28514, 28932, 29021, 29571, 29844, 29898, 30080, 30156, 30595,
    30742, 31082, 31175, 31441, 31783, 31807, 32245, 32315, 32331, 32527,
    32544, 33146, 33235, 33336, 33648, 33660, 33814, 33818, 34109, 34228,
    34309, 34426, 34572, 34784, 34872, 35770, 35775, 35903, 36879, 36929,
    37263, 37529, 38194, 38250, 38433, 38489, 38697, 38851, 39024, 39077,
    39330, 39363, 39512, 39608, 40565, 40911, 41918, 41948, 42198, 42454,
    42545, 42582, 43501, 43786, 44621, 44683, 44786, 45025, 45559, 46050,
    46471, 46796, 47420, 47426, 47541, 47751, 47895, 48110, 49662, 49716,
    50413, 50485, 50671, 50683, 51019, 51200, 51899, 52109, 52134, 53005,
    53078, 53646,
)
# fmt: on

# --- addresses ----------------------------------------------------------

# Same rules over 20-byte addresses. `pre.fund_address` raises if a mined
# address already exists in the pre-alloc. From Bogota the EIP-8483 builder
# predeploy (prefix 80) shares nibble 8 with TWO_ADDRS_EXT4 (prefix 8d31),
# adding a branch at depth 1 and shortening the extension above this group.
TWO_ADDRS_EXT4: Final = (65866, 65956)

SIXTEEN_ADDRS_BRANCH4: Final = (
    538045,
    488954,
    750271,
    375353,
    328630,
    212848,
    401147,
    665194,
    142385,
    523167,
    397065,
    167913,
    82075,
    81870,
    481613,
    82519,
)

# EXT_MERGE_TRIO's rule over addresses under nibble 7, which stays free of the
# genesis, sender and coinbase accounts on every fork from Osaka (from Bogota
# the EIP-8483 predeploys occupy 8, a and b).
ADDR_EXT_MERGE_TRIO: Final = (65888, 66716, 65550)

# Smallest addresses outside TWO_ADDRS_EXT4 sharing exactly 1 and exactly
# 3 nibbles with both: controlled branch parents above the mined group.
TWO_ADDRS_EXT4_SIBLING_DEPTH1: Final = 65545
TWO_ADDRS_EXT4_SIBLING_DEPTH3: Final = 68252

# EXT_ABOVE_DEEP_BRANCH's rule over addresses, with n restricted to 1 or
# e: the first nibbles n and n + 1 must be free of the genesis, sender and
# coinbase accounts on every fork from Osaka (from Bogota the EIP-8483
# predeploys occupy 8, a and b). Prefixes 10, 1f0, 1f8, 201b4 (x2), 201b0,
# 201c; the sibling 200.
ADDR_EXT_ABOVE_DEEP_BRANCH: Final = (
    65613,
    65872,
    65822,
    146752,
    152928,
    163618,
    82263,
)
ADDR_EXT_ABOVE_DEEP_BRANCH_SIBLING_DEPTH2: Final = 68415

# Smallest address under 201 with a fourth nibble below b: the same new
# first child for ADDR_EXT_ABOVE_DEEP_BRANCH.
ADDR_EXT_ABOVE_DEEP_BRANCH_SIBLING_DEPTH3: Final = 66634

# --- CREATE2 salts ------------------------------------------------------

# Smallest salt whose factory-created address for `DELETE_INITCODE` is a
# sibling of a mined address group: funding that address at genesis, then
# CREATE2-ing onto it and SELFDESTRUCT-ing in the same transaction deletes
# a committed account leaf (EIP-6780).
COLLAPSE_SALT: Final = 212508  # shares exactly 4 nibbles with TWO_ADDRS_EXT4
EXT_MERGE_SALT: Final = 32  # shares exactly 2 nibbles with ADDR_EXT_MERGE_TRIO
SHARE2_SALT: Final = 30  # shares exactly 2 nibbles with TWO_ADDRS_EXT4
SHARE3_SALT: Final = 2620  # shares exactly 3 nibbles with TWO_ADDRS_EXT4

# Smallest salt whose factory address for `SLOT_WRITER`'s init code
# (`Initcode(deploy_code=SLOT_WRITER)`) shares exactly 4 nibbles with
# COLLAPSE_SALT's address: a contract survivor in that branch.
SURVIVOR_SALT: Final = 22435

# Smallest salts whose created addresses fall under SIXTEEN_ADDRS_BRANCH4's
# 4-nibble prefix with 5th nibbles 0x1..0xf; with SIXTEEN_ADDRS_BRANCH4[0]
# (5th nibble 0x0) they fill a 16-child branch of deletable leaves.
SIXTEEN_SALTS_BRANCH4: Final = (
    180582,
    952249,
    486347,
    180435,
    1714432,
    662143,
    664659,
    1263774,
    4447739,
    216590,
    1338274,
    1320265,
    85523,
    1275998,
    487577,
)
