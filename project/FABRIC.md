# Fabric: remote memory access between symmetric nodes

Project layer above the imported LiteICLink code (`exiom/fabric.py`, `exiom/topology.py`,
`exiom/network.py`). It replaces the single-initiator scheme of [RMA.md](RMA.md) and is the base
of the multi-node fabric: 2 -> 4 -> 8 -> 16 nodes.

Every node is:

- a **Requester**: sends read/write requests to other nodes, several can be in flight;
- a **Responder**: executes the requests it receives on its memory window and answers them;
- a **switch**: forwards the packets of other nodes between its ports.

```
                 requests / results                      memory window
                        |                                      |
                  +-----------+      +----------+       +-----------+
                  | Requester | <--> |  switch  | <-->  | Responder |
                  +-----------+      +----------+       +-----------+
                                      |  |  |  |
                                     ports (links to the neighbors)
```

## Topology: two tiers

The way large SMP servers interconnect their processors (processors of a book all connected
together, books connected together):

- Tier 1: the 4 nodes of a group are all connected to each other (3 ports).
- Tier 2: groups are connected to each other by the remaining port(s) of their nodes.

| Nodes | Groups | Ports per node | Links between two nodes, at most |
|-------|--------|----------------|----------------------------------|
| 2 | 1 (half) | 1 | 1 |
| 4 | 1 | 3 | 1 |
| 8 | 2 | 4 | 3 |
| 16 | 4 | 4 | 3 |
| 32 | 8 | 5 | 3 |

Cabling only depends on the size the fabric is designed for (16 nodes by default), not on the
nodes present: growing 2 -> 4 -> 8 -> 16 only adds cables (`test_two_tier_growth_only_adds_cables`).
With 8 nodes of a fabric cabled for 16, the two groups are connected by one cable.

`exiom/topology.py` builds the topology (`two_tier()`, and `hypercube()` to check that nothing
depends on the topology) and the route tables at reset.

### Chassis of 8 nodes, up to 128 nodes

The same rule with `group_size=8`: one chassis of 8 nodes is one group (7 ports per node inside
the chassis), the chassis are cabled together with `inter_ports` more ports per node. Computed by
`exiom/topology.py` (`test_topology.py::test_chassis_of_8`), shortest paths, every node sending as
much to every other node:

| Nodes (chassis) | Ports per node | Cables | Links between two nodes: most / average | Most with one node down | Busiest link (pairs of nodes) |
|---|---|---|---|---|---|
| 16 (2)   | 8  | 64  | 2 / 1.47 | 2 | 8  |
| 32 (4)   | 8  | 126 | 3 / 2.14 | 3 | 38 |
| 32 (4)   | 10 | 160 | 2 / 1.68 | 2 | 8  |
| 128 (16) | 9  | 568 | 3 / 2.65 | 4 | 72 |
| 128 (16) | 11 | 688 | 3 / 2.42 | 3 | 64 |

- Two nodes of the same chassis are always one link apart. The busiest links are the cables
  between the chassis; a link inside a chassis carries at most 34 to 38 pairs at 128 nodes.
- A design of D chassis needs `8 x inter_ports >= D - 1` (a cable between any two chassis):
  `two_tier()` refuses fewer ports. 16 chassis need 2 inter-chassis ports per node.
- Node numbers are 8-bit (256 nodes), the hop limit is 6: 128 nodes fit, with one node down too.
- A fabric cabled for 16 chassis works with 2, 4 and 8 chassis installed; adding chassis only
  adds cables.
- Verified for 128 nodes: topology, routes, paths with a node down (model in Python). Not
  simulated at the packet level (see Verification for the sizes simulated).

## Routes: following the state of the fabric

- Each node keeps, per destination, the cost of each of its ports: the links to the destination
  through this port. A packet leaves by the port with the lowest cost among those that are up,
  are not the port it came from, and can reach the destination within the hop limit.
- Each node regularly sends to each neighbor its distance to every destination without going
  through this neighbor (route packets, also sent when a distance changes or a link comes up).
  The cost of a port is the distance received on it plus one; a link that goes down makes its
  port unusable until its neighbor sends its distances again.
- When a link or a node goes down, the change spreads from neighbor to neighbor and packets take
  the shortest path that is left. Requests for a node that cannot be reached any more are
  answered at once with `FABRIC_NODE`, without being sent.
- Hop limit: longest shortest path of the fabric plus 2 links of detour (6 at most).

Paths left with one node down (`test_one_node_down`):

| Fabric | Other nodes still reach each other | Longest path |
|--------|------------------------------------|--------------|
| 4 nodes | Yes | 1 link |
| 8 nodes, cabled for 16 | Not when it is one of the two nodes with the cable between the groups | 3 links |
| 8 nodes, cabled for 8 (4 cables between the groups) | Yes | 2 links |
| 16 nodes | Yes | 5 links |
| 32 nodes | Yes | 4 links |

## Packet

32-bit words, 2 to 11 words. The number of words follows from the first two words of the packet
(write request: 4, read request: 3, copy request: 6, read response: 3, write response: 2; burst
write request: 3 + words, burst read response: 2 + words); a port does not accept a packet that
has another number of words.

Links carry `link_width` bits per cycle: 32 (one word per cycle, the SerWB link), 64 or 128 (a
whole packet of up to 4 words per cycle; a burst of 8 words takes 3 cycles).

| Word | Content |
|------|---------|
| 0 (route) | `[7:0]` destination node, `[15:8]` source node, `[18:16]` hop limit, `[23:19]` sequence number on the link, `[24]` response, `[25]` flow control, `[26]` routes, `[31:28]` magic |
| 1 (transaction) | `[7:0]` tag, `[11:8]` byte enables or words of the burst - 1 (request), status (response), `[12]` write, `[13]` copy, `[14]` burst, `[31:16]` bits 47 to 32 of the word address (request), `[19:16]` words done (burst response) |
| 2 | Bits 31 to 0 of the word address in the destination window (request), read data or words copied (response) |
| 3 | Write data (write request; a burst goes on in the next words), bits 31 to 0 of the word address to copy to (copy request) |
| 4 | Copy request: `[7:0]` node to copy to, `[31:16]` bits 47 to 32 of the word address to copy to |
| 5 | Copy request: words to copy - 1 |

- Burst: 1 to 8 consecutive words (`FABRIC_BURST_WORDS`) read or written by one request (`burst`,
  `count`, `data` of `requester.sink`; `count` and `data` of the result). The words are accessed
  one after the other until the first error; the response gives the number of words done. A write
  burst of 8 words carries 256 bits of data in 11 words (73 % of the packet, 25 % for a single
  write).
- Word addresses are 48-bit: a window can be up to 2^48 words of 4 bytes. A node of 4 TiB uses
  40 bits; 128 nodes of 4 TiB are 512 TiB.

- Word 0 is all a node needs to forward a packet. Up to 256 nodes.
- Hop limit: links the packet may cross, decremented by each forwarding node.
- Bit `[26]` of word 0 marks a route packet (word 1: first destination, words 2 and 3: 10
  distances of 3 bits each); like flow control packets, it only goes to the neighbor.
- Tag: slot of the request in the Requester and generation of this slot. A response arriving
  after its request timed out does not match the request that reuses the slot and is dropped.

## Flow control: no packet dropped, no deadlock

- Each port stores the packets it receives in one queue per class. The class of a packet is
  (request or response, links already crossed).
- **Credits**: a node only sends a packet when the queue of its class has room on the other side
  of the link. Ports exchange flow control packets with, per class, the packets received (R) and
  the packets accepted in total (L = R + free places); the sender compares L with the packets it
  sent (S). A packet that has to wait stays where it is and does not block the other classes or
  the other ports.
- **No deadlock**: a packet waiting in a queue "h links crossed" only waits for a queue "h + 1
  links crossed" of the next node; requests wait for responses, and responses are always accepted
  by their Requester. No cycle of packets waiting for each other can form, whatever the topology
  and the routes.
- A packet that does not fit in its queue is not accepted, and is sent again (see below).
- Link down: the queues and the credits of the port are reset, packets for this port are
  discarded instead of stalling the node.

Cost: `2 * max_hops` queues per port (10 with a hop limit of 5), `queue_depth` packets each.

## Retransmission: packets lost on a link are sent again

- Each port numbers the packets it sends (5-bit sequence number) and keeps up to 8 of them until
  its neighbor has acknowledged them. Flow control packets carry the acknowledgment: the next
  sequence number the neighbor expects.
- A port only accepts the packet it expects. After a lost packet, the following ones are
  discarded and the sender starts again from the missing one: at once when a later packet shows
  the gap (the flow control packet asks for it), or after `retry_timeout` cycles without
  acknowledgment (last packet lost, or acknowledgment lost).
- Result: packets are delivered once and in order on every link, so a request is executed once
  and requests from one node to another stay in order, on links that lose packets.
- Flow control and route packets are not numbered: they carry a state, and the next one replaces
  a lost one.
- Not covered: packets in a node or on a link that goes down are lost (their requests end with
  `FABRIC_NODE` or `FABRIC_NO_RESPONSE`), and requests are not sent again end to end. A link that
  stays up without passing any packet is retried forever.

Counters per port: `retransmits`, `rx_discards`.

## Throughput

- Switch: each group of inputs (the Responder, the Requester, each port) proposes one packet per
  cycle, the next of its inputs that has a packet, in turn; each output (each port, the Requester,
  the Responder) takes one of the packets proposed to it, in turn. Every port can receive a packet
  and send a packet in the same cycle. The packets of an input keep their order, and a packet
  that has to wait does not block the others.
- Ports send packets back to back; flow control packets are sent at once when the neighbor has no
  credit left.
- The Requester takes a request per cycle; the Responder executes a request from the head of its
  buffer (a request every two cycles with a memory answering in one).
- With links of 128 bits per cycle a packet takes one cycle on the link.

Requests per 1000 cycles, writes sent as fast as the nodes accept them, word-level links
(`test_throughput` keeps floors about 25 % below):

| Fabric | 32-bit links | 128-bit links |
|--------|--------------|---------------|
| 2 nodes, one way | 148 | 383 |
| 2 nodes, both ways | 177 | 614 |
| 4 nodes, 3 nodes to one | 426 | 490 |
| 4 nodes, all to all | 889 | 1504 |
| 8 nodes (one cable between the groups), all to all | 283 | 839 |
| 16 nodes, all to all | 1022 | 3033 |

Bounds now: a Responder executes a request every two cycles (500 requests per 1000 cycles per
destination node, reached with 3 nodes writing one); a Requester has 8 requests in flight by
default; with 8 nodes of a fabric cabled for 16, the single cable between the two groups.

## Performance scenarios: where the limit is

`test/test_fabric_perf.py` (nightly; a 4-node version on every push) measures, per node and per
link, two chassis of 8 nodes (16 nodes, 8 ports per node, 128-bit links). The nightly workflow
publishes the full tables (per node: throughput as source and as destination, latency, Responder
queue, packets forwarded; per link: packets) in its summary and as the `fabric-perf` artifact.
Requests and words per 1000 cycles, whole fabric, with the two memories of a node: Wishbone
(`FabricResponder`, one word every two cycles) and memory port (`FabricPipelinedResponder`, an
access per cycle):

| 8 requests in flight per node | Words: Wishbone | Words: memory port | Average latency (cycles) | Busiest cable between chassis (packets) |
|---|---|---|---|---|
| Single words, to all the nodes        | 5464 | 5774  | 21 / 20   | 409 / 427 |
| Bursts of 8 words, to all the nodes   | 6109 | 13663 | 129 / 66  | 60 / 133  |
| Bursts of 8 words, inside the chassis | 6105 | 13247 | 125 / 65  | 0 / 0     |
| Bursts of 8 words, all to node 0      | 658  | 1454  | 711 / 363 | 26 / 44   |

| Copies of 64 words asked by every node | Words copied: Wishbone | Words copied: memory port | Cycles per word | Busy retries |
|---|---|---|---|---|
| Sources all different, inside the chassis   | 3606 | 6564 | 4.4 / 2.4 | 0 / 0      |
| Sources all different, to the other chassis | 3556 | 6400 | 4.5 / 2.5 | 0 / 0      |
| All from node 0, one copy at a time per node | 324 | 500  | 33 / 23   | 1119 / 960 |
| All from node 0, 2 copies at a time (default) | 420 | 734 | 25 / 14   | 572 / 458  |
| All from node 0, 4 copies at a time          | 446 | 818  | 25 / 14   | 393 / 331  |

What the numbers say, in the order the limits appear:

1. **The Responder with a Wishbone memory**: one memory word every two cycles, one request at a
   time. A node serves at most 500 words per 1000 cycles whatever the traffic: bursts to all the
   nodes fill every Responder (61 bursts of 8 words out of 62.5 possible, queues full); the
   hotspot is exactly one Responder; a copy costs 4.4 cycles per word because the Responder of a
   node reads the words it copies from and writes the words copied to it. **With the memory
   port** the Responder sends an access per cycle and does not wait for the answers: bursts and
   copies about double (1000 words per 1000 cycles per node at most). Single words gain little:
   their limit is the 8 requests in flight per node and the 20 cycles of a round trip.
2. **Copies at a time per source node** (`copy_lanes`): with one source for all and one copy at
   a time, the node that copies is free between two copies (about 1000 retries); with the memory
   port it copies 500 words per 1000 cycles where its memory could give 1000. Two copies at a
   time (the default) give 734, four give 818; the rest is the time between a refusal and the next
   try of the nodes that ask (`busy_wait` of `FabricPool`).
3. **The links are not the limit at this size**: traffic inside the chassis and traffic to all
   the nodes give the same throughput; the busiest cable between the chassis carries 427 packets
   per 1000 cycles with single words (a 128-bit link moves 1000) and 133 with bursts (3 cycles
   each). The single path per destination will matter with more chassis (72 pairs of nodes on the
   busiest cable at 128 nodes), which the simulator does not reach.

## Semantics

- Every request gets exactly one result, identified by its tag. A failed request only fails
  itself.
- Writes are acknowledged by the node that executed them.
- Requests from one node to another are executed in the order they were accepted, as long as
  the links of their route do not change state; results are returned as they complete.
- Up to `requests` requests in flight per node (8 by default); the Requester applies
  backpressure beyond that.

| Status | From | Meaning |
|--------|------|---------|
| `FABRIC_OK` | Destination | Executed |
| `FABRIC_RANGE` | Destination | Outside its window, not executed |
| `FABRIC_RO` | Destination | Write to a read-only window, not executed |
| `FABRIC_BUS` | Destination | Memory bus error |
| `FABRIC_TIMEOUT` | Destination | Memory did not answer |
| `FABRIC_NODE` | Requester or node on the way | Destination not reachable (unknown, or no path within the hop limit): not executed |
| `FABRIC_LINK` | Requester | No link up on this node: not confirmed, may have been executed |
| `FABRIC_NO_RESPONSE` | Requester | No response within the timeout: not confirmed, may have been executed |

Node or link down, once the routes have followed (a few route packet periods): requests to a node
that cannot be reached are answered with `FABRIC_NODE`, all the others are served by the paths
that are left. Requests in flight through the link when it goes down, or sent before the routes
have followed, can end with `FABRIC_NODE` or `FABRIC_NO_RESPONSE`.

## Copies and global addresses

**Copy request.** A request can ask a node to copy up to 65536 words (256 KiB) of its window to the window
of another node (`copy`, `copy_dst`, `words` of `requester.sink`; on the wire: a write request
with the copy bit, answered like a read with the number of words written). The node that receives
it (`FabricCopy`) reads the words in its own window and writes them to the destination node with
its own burst requests, `copy_window` bursts in flight (default 4): the data goes straight from the
source node to the destination node, whichever node asked. The other nodes forward a copy request
like any request; switches and ports are not modified.

- A node runs `copy_lanes` copies at a time (default 2). A copy request received while they are
  all running is refused at once with `FABRIC_BUSY`: it never waits in the Responder, so nodes
  copying to each other cannot wait for each other, and the Responder keeps serving the other
  requests during a copy.
- The requests of the copies share the slots of the Requester of the source node with the
  requests of its user, served in turn.
- Result: first error and words written. Source words outside the window: `FABRIC_RANGE`, nothing
  copied. Error on the way (destination window, node that cannot be reached, memory error): no
  more word is read, the words already written stay. Statuses 8 and 9 in a copy result are those
  of the requests of the source node ("not confirmed").
- Bursts are not written in order: source and destination must not overlap.
- Timeout of a copy request: `copy_timeout` (default 32 x `request_timeout`) plus 8 cycles per
  word to copy.

**Global addresses** (`exiom/pool.py`). The windows of the nodes seen as one address space: global
word address = node x 2^`window_bits` + word in the window (`window_bits` up to 48; 40 for nodes
of 4 TiB). The map is static and computed (every
node owns the same number of addresses): no table to keep consistent between the nodes. Which
address holds what (allocation, migration, reclaim) stays with the software above.

`FabricPool(node, window_bits, chunk)` takes one operation at a time with global addresses:
`POOL_READ`, `POOL_WRITE` (one word), and `POOL_COPY` (`words` words from `adr` to `dst_adr`,
wherever they are). A copy is cut in copy requests of at most `chunk` words, each inside the
window of one source node and one destination node, so a copy can start in a node and go on in
the next ones; a source node that is busy is asked again (`busy_wait`, `busy_retries`).

Cost (simulation, copy of 120 words, cycles per word from the copy request to its result):

| | 32-bit links | 128-bit links |
|---|---|---|
| One request per word (before bursts) | 8.6 | 3.7 to 6.0 |
| Bursts of 8 words | 2.6 | 2.4 |
| Bursts of 8 words, nodes with the memory port | 2.3 | 1.5 |

With a Wishbone memory the limit is the Responders (one memory word every two cycles, at the
source to read and at the destination to write). With the memory port (see Performance
scenarios) a 32-bit link becomes the limit again (11 cycles for a burst of 8 words).

## Control frames: commands from a host

`exiom/frame.py`, for a node placed between the network card of a server and the fabric. The host
sends a command in an Ethernet frame (EtherType 0x88B5) to the MAC address of the node: read,
write or copy with global addresses, and a request id. `FabricFrame` runs it with `FabricPool`
and sends a reply frame back (status, read data or words copied, request id). The data of a copy
goes from the source node straight to the destination node: it does not go through the host or
its network card.

- Byte streams with `last` (frames without preamble and FCS, the user side of a MAC). The MAC and
  the PHY to the network card are not part of it.
- Only these frames are handled. The other frames are ignored: they are not forwarded through the
  fabric (the fabric does not replace the network of the hosts).
- One command at a time: a command received while another one runs is dropped and counted; the
  host sends it again when the reply does not come. Commands cut short or with an unknown
  operation are dropped and counted.
- Addresses outside the pool are answered with `FABRIC_NODE`.

## RoCE target: RDMA from commodity network cards

`exiom/roce.py`, the first step of the centralized design (GPU servers with their own RDMA network
cards, memory servers with the fabric). The network cards of the GPU servers are the requesters
of Reliable Connected queue pairs; `FabricRoCE` is the responder. A READ or a WRITE names a memory
region (R_Key) and a virtual address; the page table of the region gives the global address of
each page in the pool, so the pages of a region can be anywhere in the fabric. The memory is
reached with `FabricPool`.

- RoCEv2 over IPv4 (UDP port 4791): RDMA WRITE FIRST/MIDDLE/LAST/ONLY and RDMA READ REQUEST,
  answered with ACK, NAK and READ RESPONSE FIRST/MIDDLE/LAST/ONLY. Other opcodes get a NAK
  "invalid request".
- PSN: a packet after a missing one gets one NAK "PSN sequence error" and the requester goes back
  (go-back-N); a duplicate WRITE is acknowledged again without being written; a duplicate READ is
  run again (the requester asks again when a response is lost).
- ICRC checked on receive (bad packets dropped and counted) and computed on send; IPv4 header
  checksum on send, UDP checksum 0.
- R_Key, range and access (read, write) of the region checked: NAK "remote access error". An
  error of the fabric (node that does not exist, memory error) gives a NAK "remote operational
  error". After such a NAK the packet is skipped: the requester ends the message in error.
- ECN: a packet marked CE makes a CNP to its requester, at most one per `cnp_interval` cycles.
- Queue pairs, memory regions and page table entries are written by the host (`qp_cfg`, `mr_cfg`,
  `pt_cfg`); there is no connection manager in the FPGA.
- Protection domains: a queue pair reaches only the regions of its domain (its tenant); the R_Key
  of a region of another domain is unknown to it (NAK "remote access error").
- Page table entries have a resident bit. A packet that meets a page not resident is dropped
  without answer and the entry goes to the host (`miss`); the requester sends the packet again.
  A write sets the dirty bit of its page (cleared by the host, `dirty_cfg`). `idle` and `packets`
  let the host wait for the end of the packet being processed.

First version, for the protocol and not yet for the throughput (see Wide data path for the
version at 200 Gb/s):

- One byte per cycle, one word of the pool at a time: a READ takes about 26 cycles per word, a
  WRITE about 30 (2 nodes, 256-byte packets), so about 35 MB/s at 250 MHz.
- Two received frames wait at most: a frame coming while two wait is dropped and counted, and
  the requester sends it again (sequence NAK or timeout). A requester at full rate goes through
  this all the time; the tests check that the data is right anyway.
- Addresses and lengths multiple of 4 bytes (byte `a` of a region is lane `a % 4` of its word).
- No SEND, immediate data, atomics or requester side; ARP and the queue pair setup are left to
  the host.
- The ICRC follows IBA Annex A17 as the Linux software RoCE driver computes it; it is checked here
  against the software model of the tests only. Talking to a real network card is the check
  (phase 2 of the plan).

## Memory tiers: host software of a memory server

`exiom/tier.py`, in Python for the simulation; the same steps go to the driver of the card on
hardware. The memory of the fabric is a cache of the persistent layer (NVMe, the RoCEPool storage
layer): each page of a region has a place on NVMe, and a frame (DRAM page) while it is resident.

- `MemoryServer.region()`: page table entries and NVMe pages of a region, written in the journal;
  pages start not resident (zeros until written).
- `service()`: the misses given by the target; the page is read from NVMe into a free frame and
  made resident. With no free frame, the oldest page brought in that is not pinned is evicted:
  made not resident, then the host waits for the end of the packet being processed, then writes
  the page to NVMe if it is dirty.
- `flush()`: dirty pages to NVMe (dirty bit cleared before the copy, so a write during the copy
  marks the page again).
- `recover()`: after a power loss, the regions come back from the journal on a fresh target,
  every page not resident; the data comes back from NVMe on the first access. Writes after the
  last flush of their page are lost.
- `connect()`: queue pair context from the connection exchange (out of band) into the target.

A READ dropped on a miss is run again when the requester sends it again, maybe after the messages
sent after it: like any READ run again in RC it can see their writes, so a client that writes
bytes it has just asked to read fences the write (`IBV_SEND_FENCE`). Eviction is first in, first
out (the target does not report the pages used). `SimDriver` moves the frames directly in the
memories; `CardDriver` moves them with the DMA of the card (see Host channel).

## Host channel: registers and DMA of the card

`exiom/host.py`. The host of a memory server reaches the card only through it, as through the
PCIe BAR and the DMA of the card:

- `FabricHost.bus`: Wishbone slave with the registers of the RoCE target (queue pairs, memory
  regions, page table entries staged then committed, dirty bits, misses taken by reading them,
  counters) and of the DMA. The register map is in the module. On hardware it goes behind the
  PCIe BAR (LitePCIe, not connected yet).
- DMA: words between the host memory and global addresses of the pool, one transfer at a time,
  with the first error of the pool and the words done. `FabricHost.host` is the host memory side
  (PCIe on hardware); `HostMemory` is its model, with a latency per word.
- `PoolArbiter`: the pool of the node shared by the RoCE target and the DMA, in turn.
- `CardDriver` (`exiom/tier.py`): the driver, with the interface of `SimDriver`: the memory tiers
  run on it unchanged, pages moved through a bounce buffer in the host memory.

One word at a time, as the rest of this first version: the DMA is for the protocol, not for the
throughput of the PCIe link.

## Connections and addresses by key

`exiom/connect.py`, host software next to the memory tiers. A client (the library of a GPU server)
talks to the memory server over TCP, out of band (4-byte length, then a JSON object):

- `connect` / `disconnect`: the client gives its queue pair (QPN, first PSN, MAC, IP, UDP source
  port) and its tenant; the server takes a queue pair of the target, writes its context with the
  protection domain of the tenant, and answers with the QPN of the target, its path MTU and the
  region of the tenant. The client (the exiom backend of the RoCEPool global address library)
  sets the path MTU of its queue pair to it.
- Addresses by key, one region per tenant: `alloc` gives a place for a key (always a new one),
  the client writes the value with RDMA WRITE, `commit` makes it the value of the key; `lookup`
  gives the place of the committed value and a lease: the client reads with one RDMA READ by
  address, and can keep the address for the lease. `free` removes a key.
- Space given back (freed, or replaced by a commit) is given out again only after the leases of
  the addresses already given: a kept address never shows another key's value.
- Journal (a file, each record synced): tenants and key changes. `recover()` rebuilds the
  committed keys after `MemoryServer.recover()`; allocations not committed are dropped.

This is the "lookup once, then read by address" path measured in RoCEPool (reads by address 1.4
to 2.4 times faster than by key on the software RDMA emulator). The allocator is first fit with
merged free ranges, 64-byte aligned.

## Wide data path: 200 Gb/s

`exiom/wide.py` and `exiom/roce_wide.py`. `FabricRoCEWide` is the RoCE target with frames as beats
of 64 bytes (`dw=64`, 512 bits) or 128 bytes (`dw=128`), the same protocol, configuration and
status as `FabricRoCE`, so the host channel and the memory tier software drive either.

- Receive: the ICRC is checked at one beat per cycle (`WideICRC`); frames go into slots of the
  receive buffer (4 slots of one 4 KiB-MTU frame), dropped and counted when all are taken.
- ICRC at one beat per cycle: the bytes the CRC covers (IP header to the ICRC, a multiple of 4
  bytes for every RoCEv2 packet) do not line up with the beats, so the engine lines them up from
  the end: zero bytes in front, from a start value that these zero bytes bring to the seed (the
  CRC register is linear and a zero byte is an invertible step). The frame length is in the first
  beat (IPv4 total length), so each beat gives at most one beat of CRC input, from it and the beat
  before at a fixed offset. The engine is five stages: the beat taken and where its CRC input is; lining it up; its data term,
  in two (the
  CRC register is linear: after a beat it is the register after `dw` zero bytes XOR a term of the
  beat alone, a XOR of up to `8*dw` bits per bit); the register, whose only loop is a XOR of its
  32 bits. Receive sees the beats five cycles after the engine, the ICRC ready at the last beat.
  XOR trees for synthesis (`crc_impl="xor"`), table lookups for simulation: the same function
  (`test_fabric_icrc_wide.py` checks both).
- Processing in two stages. The decision stage checks a packet (queue pair, PSN, R_Key, range,
  pages through the page table: two lookups, a packet spans at most two pages) and updates its
  queue pair: two cycles per packet. The mover moves the lines of the packets, one per cycle,
  the packets back to back: a WRITE from its receive slot to the DRAM, a READ response from the
  DRAM to the transmit lines. The ACK of a write waits in the transmit queue for the mover to have
  written its data.
- Memory: the pages of the memory server are in its DRAM, through a wide port (`WideMemory`: lines
  of `dw` bytes, one command per cycle, in-order reads; the port of a DRAM controller on
  hardware). A packet at an address that is a multiple of `dw`, with its pages here and resident,
  takes the fast path; pages of other nodes (through the fabric) and addresses that are not
  multiples of `dw` take the word path; pages not resident are misses.
- Transmit: header and payload lined up in the beats, which go through a FIFO of 8 beats to the
  network, the ICRC engine taking them as they enter it: the beats with ICRC bytes wait at the
  output for the ICRC of their frame (with frames back to back the FIFO holds enough beats that
  they do not); a READ response streams from the transmit lines (a FIFO of 256 lines, the reads
  issued while there is room).
- DMA (`FabricHost` with `wide_mem` and `wide_host`): a transfer of whole lines to or from the DRAM
  moves one line per cycle, up to `dma_lines` (256) lines in flight: more than a PCIe read takes.
  Transfers can be queued (`REG_DMA_QUEUE`, 8 at most): the reads of one go while the lines of
  the one before are written, so transfers that follow each other pay the PCIe latency once.
- The DRAM and the host memory on the card (`exiom/wide_axi.py`, `WideAXI`): the wide ports on the
  AXI ports of the HBM (lines striped over pseudo-channels, AXI3 256 bits: all 32 in sys on the
  card, or in their own clock up to 450 MHz) and of the DMA IP's slave bridge (AXI4 512 bits at
  250 MHz, its own clock), the reads
  answered in order per port, a read held while a write of its line is not acknowledged (AXI
  does not order them), the end of a transfer to the host once its writes are acknowledged.
  Tested against models of both blocks (`test_wide_axi.py`, with a check that the test sees the
  read-after-write hazard without the table); bandwidth in `PLATFORM.md`. Per channel only the
  line and direction of a command cross to the channel; the data of a write goes in a FIFO of
  its own, its beats sent once its address has gone. Yosys (CI) on the first version: a channel's
  compare of a read with the writes in flight was its longest path (9 levels; 11 on the PCIe
  bridge with 32 writes in flight): two register stages now (6 and 9), and 32 channels with a
  line-wide command FIFO each took 214k LUTs as memory, hence the narrower FIFOs.

Measured in simulation (`test_fabric_roce_wide.py`, `test_fabric_host_wide.py`), bytes per cycle:

| Traffic | Beats per cycle | Payload bytes per cycle |
|---|---|---|
| WRITE, 4 KiB packets back to back, 1 MiB, 64-byte beats | 0.995 (no packet dropped) | 62.7 |
| READ of 256 KiB (64 responses of 4 KiB), 64-byte beats | 0.999 on the network side | 63.0 |
| WRITE, 256 KiB, 128-byte beats | 0.980 (with the last ACK) | 121.6 |
| READ of 256 KiB, 128-byte beats | 0.999 | 123.9 |
| DMA 64 KiB, DRAM to host / host to DRAM (PCIe latency 100 cycles) | 0.98 / 0.91 lines | 63 / 58 |

Synthesis estimate (Yosys 0.9 in CI, `bench/fabric/resources.py --roce-wide`, VU13P; 16 queue
pairs, 16 regions, 1024 page-table entries; logic levels: LUTs, MUXFs and carries on the longest
path between registers):

| Configuration | LUT | FF | LUT RAM | Block RAM | Logic levels | LUT % of VU13P |
|---|---|---|---|---|---|---|
| ICRC engine, 64-byte beats | 6509 | 2018 | 0 | 0 | 6 | 0.4 |
| RoCE target, 64-byte beats | 36929 | 16483 | 2854 | 59 | 12 | 2.3 |
| ICRC engine, 128-byte beats | 14437 | 3787 | 0 | 0 | 7 | 0.8 |
| RoCE target, 128-byte beats | 54549 | 22190 | 4134 | 122 | 12 | 3.5 |

From 23 and 25 levels before the pipelining for the clock: the checks of a packet against its
queue pair and the regions as registers before the decision (IDLE, CHECK, DECIDE: two cycles
more per packet, a 4 KiB packet being 64 or 32 beats); the length checks, the received ICRC and
the header checks of the receive path taken on the beats before they reach it; the ICRC engine in
five stages; the page table read of a write from the registers of the decision (WRITE-ADDR); the
slots given back counted a cycle later. The longest paths left are address arithmetic (offset in
the region, page table entry) and the state of a queue pair. This Yosys maps no carry chains for
this family (adders and comparators as LUTs), so paths with arithmetic count more levels than on
the device; the clock is Vivado's to tell.

Vivado timing (`bench/fabric/vivado.py`; Vivado 2025.2 on the AWS FPGA Developer AMI, run by
rocepool-fs's aws-test workflow in its vivado mode; xcvu47p-fsvh2892-2-e, the device of the AWS F2
instances, UltraScale+ like the VU13P; the target alone, out of context, 16 queue pairs, routed):

| Configuration | Clock asked | WNS | Clock reached | Gb/s at it | LUT | FF | Block RAM |
|---|---|---|---|---|---|---|---|
| 128-byte beats | 195.3 MHz | +0.587 ns (met) | 220.6 MHz | 225.9 | 34512 | 23037 | 62 |
| 64-byte beats | 390.6 MHz | -0.792 ns | 298.3 MHz | 152.7 | 23028 | 17249 | 33 |

Whole chip (`eth128_195`, run gh-46378664598): the 128-byte target behind two 100G MACs
(`cmac_usplus` IP, CAUI-4 on GTY, AXI4-Stream at 322 MHz; CMACE4_X0Y0 with GTs X0Y0~X0Y3,
CMACE4_X0Y1 with X0Y12~X0Y15), the ports of `exiom/eth_ports.py` (store and forward per port,
learned addresses for transmit), block RAM in place of the DRAM; placed and routed in context:

| Clock | Asked | WNS | Clock reached |
|---|---|---|---|
| sys (target, ports' sys side) | 195.3 MHz | +0.528 ns | 217.8 MHz |
| MAC 0 user clock | 322.3 MHz | +0.213 ns | 345 MHz |
| MAC 1 user clock | 322.3 MHz | +0.305 ns | 356 MHz |

42541 LUT, 43095 FF, 120 block RAM tiles (of which the memory standing in for the DRAM: most),
2 of 8 CMACs. The first run of it failed at 195 MHz by 2.2 ns: the route from the far MAC's
port to the target (93% of the delay in the routes); a register stage at the output of the ports
and between the ports and the MACs closed it. Not in it yet: the PCIe and the DRAM controller.

The board is the Alveo U55C (`PLATFORM.md`): runs from here on place the two MACs on the CMAC
sites and GTs of its QSFP28 cages (CMACE4_X0Y3 and X0Y4), not the first ones the IP offers.

With the READs answered packet by packet (READ contexts, #41) and the MACs on the U55C's QSFP28
sites (run gh-47138743231, 2026-12-03, xcvu47p-fsvh2892-2-e):

| Configuration | WNS sys (195.3125 MHz) | sys Fmax | MAC clocks (WNS) | LUT | FF | BRAM |
|---|---|---|---|---|---|---|
| Target alone, 128-byte beats | +0.432 ns | 213.3 MHz | | 41,424 | 27,623 | 62 |
| Whole chip, 2 x CMAC (U55C sites) | +0.165 ns | 209.7 MHz | tx +0.265 / +0.165, rx +1.421 / +1.442 | 50,469 | 47,375 | 120 |

The target's worst path: the processing state to a page table address (13 levels, 73% routes).
The whole chip's: a CMAC reset synchronizer to the reset of a port's counter (1 level, routing).

The 128-byte target closes at the clock of 200 Gb/s with 13% to spare; its worst path is routing
(5 levels, 89% of the delay in the routes). At 64 bytes the worst path is the address of the page
table read of a write: the state of the decision to the block RAM address through the offset in
the region (14 levels, 6 of them carries). The MAC, the PCIe and the ports of the target are not
in this: with them the margin is what tells.

200 Gb/s is 25 GB/s: 64 bytes per cycle at 390 MHz, or 128 bytes per cycle at 195 MHz. The
clock reached is the implementation's (Vivado); the simulation gives bytes per cycle. The fast
path needs the page here: pages of other memory servers go through the fabric, whose links carry
32 to 128 bits per cycle each, and move a word at a time in this version.

## Interfaces

- `FabricNode(node_id, size, ports, routes, max_hops, ...)`: one node (`routes`: costs at reset,
  from `Topology.costs()`). `requester.sink`
  (requests: `we`, `dst`, `adr`, `dat_w`, `sel`; `requester.tag` gives the tag of the request
  being accepted), `requester.source` (results: `tag`, `we`, `status`, `dat_r`), `responder.mem`
  (memory window).
- `node.ports[p].sink` / `.source`: packet streams of port p. The fabric does not depend on
  SerWB: `node.connect_serwb(core, port=p)` attaches a port to a `SERWBCore` (SerWB port 2, next
  to the SerWB MMAP port); the networks of the tests connect the streams directly.
- `FabricNetwork(topology, size, ...)`: the nodes of a topology and their links.
- `FabricWishbone(node, dst, size, origin)`: Wishbone slave on the window of one remote node, one
  access at a time.
- `FabricPool(node, window_bits, chunk)`: reads, writes and copies with global addresses, one
  operation at a time.
- Memory of a node: `responder.mem` (Wishbone master), or with `FabricNode(pipelined=True)` the
  memory port `responder.cmd` / `responder.rsp` (`exiom/memory.py`): one word access per command,
  answers in the order of the commands, like the native port of a memory controller.
  `FabricMemory` puts a block RAM behind it, `FabricMemoryWishbone` a Wishbone slave. With the
  memory port all the words of a burst are accessed even after an error in the burst, and a
  request whose answers are missing reports no word done.

## Limits

- Retransmission is per link: a request lost with a node or a link that goes down is reported,
  the user decides.
- A node only learns the state of the fabric from its neighbors: while a change spreads,
  requests can fail (see above).
- At most 6 links on a path (12 classes per port, one flow control packet). Distances are 3-bit.
- With a SerWB link, use CRC on the cores and `with_auto_retrain=True` on the Master PHY.
- A Responder with a Wishbone memory executes one request at a time, two cycles per word; with
  the memory port, one word per cycle (see Performance scenarios).
- Copies: `copy_lanes` at a time per source node (see Copies and global addresses). A host asks
  them with control frames, one command at a time per node.
- One path per destination. Spreading the traffic over the paths of the same length was
  evaluated with the topology model and not implemented: with chassis of 8 and 9 ports per node
  there is one cable between two chassis, so nothing to spread (busiest cable at 128 nodes: 72
  pairs of nodes with one path, 73.5 with an even split); with 11 ports per node it would go from
  64 to 45.5. More cables between the chassis come first.

## Verification

```sh
python3 -m pytest -v test/test_topology.py test/test_fabric.py test/test_fabric_network.py \
    test/test_fabric_copy.py test/test_fabric_burst.py test/test_fabric_address.py \
    test/test_fabric_pipelined.py test/test_fabric_perf.py test/test_fabric_frame.py \
    test/test_fabric_bench.py test/test_fabric_sim.py test/test_fabric_roce.py \
    test/test_fabric_tier.py test/test_fabric_host.py test/test_fabric_connect.py \
    test/test_fabric_roce_wide.py test/test_fabric_host_wide.py
```

- `test_topology.py`: two-tier sizes (2 to 32 nodes), growth only adds cables, costs, paths left
  with any one node down; chassis of 8 nodes up to 128 nodes (cables, longest paths, busiest
  link, a node down, growth from 2 to 16 chassis, too few inter-chassis ports refused).
- `test_fabric.py`: two nodes, connected directly and through SerWB (word-level PHY model):
  requests in flight, queueing, both directions, errors isolated to their request,
  late response, link down (with a sweep of the moment the link is lost), backpressure with the
  smallest buffers, invalid packets, Wishbone. Packets lost: a request, a response, several in
  a row, flow control packets, and one packet out of 8 at random in both directions: everything
  executed once, in order, nothing reported lost.
- `test_fabric_network.py`: 4 nodes (two-tier and hypercube), 8 nodes (cabled for 16 and for 8)
  and 16 nodes: all nodes to all nodes, random traffic checked against a model, hotspot, node cut
  and back, cable cut and back (requests go around), smallest buffers, route packets in several
  parts, and 4 and 8 nodes with one packet out of 10 lost on every link.
- `test_fabric_copy.py`: 2 and 4 nodes. Copies asked by a third node, by the source, by the
  destination and inside one node (the node that asked executes and forwards nothing); errors
  (source and destination out of the window, nodes that do not exist, memory that does not answer
  or answers with an error); second copy refused while one runs, two copies at a time from the same node; every node copying to the next
  one at the same time; copies with the other traffic; packets lost on every link; destination
  and source node cut off during a copy. Global addresses: reads and writes, copies longer than a
  copy request and going from a node to the next ones, copy running past the last node, two nodes
  asking the same source node.
- `test_fabric_burst.py`: bursts of every size on 32, 64 and 128-bit links and through SerWB, to
  the other node and to the node itself; errors (out of the window, read-only, memory error or no
  answer in the middle: words before done, words after not); sizes that are not valid; 8 bursts
  in flight in both directions with packets lost; bursts forwarded over 3 links.
- `test_fabric_address.py`: two nodes with windows of 4 TiB (memory model: pattern of the address
  and the last words written): reads, writes and copies at addresses over 32 bits, end of the
  window, global addresses of 128 nodes of 4 TiB, copy from the end of a node to the next one.
- `test_fabric_pipelined.py`: nodes with the memory port. The tests of the bursts, of the copies,
  of the global addresses and of the 4-node networks run again with them; plus every status,
  errors and missing answers with 8 requests in flight, a memory that stalls or stops taking
  accesses, a Wishbone slave behind the port, and the rate (1 word per cycle against 0.5).
- `test_fabric_frame.py`: control frames: copy, write and read asked by frames (the data of the
  copy does not go through the node that receives the frames), errors of the pool in the reply,
  frames that are not commands (other EtherType, other destination, broadcast, cut, unknown
  operation), a command during another one, a reply taken slowly.
- `test_fabric_roce.py`: RoCE target against a software model of the RC requester of a network
  card (go-back-N, timeout), the region spread over the pages of node 1 in another order: writes
  and reads of one and several packets, over two pages, of length 0; packets lost in both
  directions (a write packet, a read response, an ACK); 12 messages back to back with frames
  dropped while two wait; NAKs for an unknown R_Key, out of the region (after, before), a
  read-only region, an address not aligned, SEND, errors of the fabric in a read and a write;
  bad ICRC, unknown queue pairs, other UDP port and IP dropped without answer; CNP on CE marks;
  responses taken slowly by the network card.
- `test_fabric_tier.py`: memory tiers with the RoCE target: a region of 8 pages on 4 frames
  (misses, evictions, write backs, a pinned page never evicted, the data right in memory and on
  NVMe); power loss after flushes and a write not flushed: on a fresh target the regions come back
  from the journal, the data from NVMe, the write not flushed is lost.
- `test_fabric_host.py`: host channel: identification, DMA both ways, DMA running into a node
  that does not exist (error, words before it done); the memory tier scenarios again (8 pages on
  4 frames, power loss) with the driver going through the registers and the DMA only, the DMA and
  the RoCE target sharing the pool.
- `test_fabric_connect.py`: messages, allocator (first fit, merge, double free refused), keys
  (not visible before commit, new place per version, space held until the leases end, errors),
  recovery from a journal file (committed keys back, not committed dropped), the exchange over a
  TCP socket (queue pairs given and given back); with the RoCE target, two tenants storing and
  reading the same key by address, and a tenant refused on the region of the other.
- `test_fabric_roce_wide.py`: wide RoCE target: writes and reads of one and several 4 KiB packets
  through the page table, aligned (one line per cycle) and not (word path), over two pages, of
  length 0; pages of node 1 through the fabric; losses both ways, NAKs, bad ICRC, unknown queue
  pair; a page not resident (miss, then the retransmission goes through); throughput of WRITE
  streams (256 KiB and 1 MiB) and of a 256 KiB READ, 64- and 128-byte beats.
- `test_fabric_host_wide.py`: wide DMA both ways and its rate; the memory tiers through the card
  (registers, wide DMA) while the network card writes and reads 32 KiB through the wide target.
- `test_fabric_perf.py`: performance scenarios (see above), with floors about 25 % under the
  rates measured.
- `test_fabric_bench.py`: the benches of `bench/fabric/sim.py` with the Migen simulator: two nodes
  with the bit-level generic PHYs, and 4-node networks with one hardware sequencer per node.
- `test_fabric_sim.py`: the same benches with Verilator (runs in CI): two nodes bit-level, and
  networks of 4 nodes (32-bit and 128-bit links, with and without losses). The Verilator build
  of 8 nodes and more needs more memory than the CI runner has; they run with the Migen
  simulator.

`test/fabric_sim.py` runs the Migen simulator with a faster equivalent of its statement grouping
(the original takes minutes to start on 8 nodes and more), and makes Migen number the objects of
a design without searching them (same names; building 16 nodes of 8 ports: 51 s to 7 s).

Sizes simulated at the packet level: up to 16 nodes. With chassis of 8 nodes (8 ports per node),
16 nodes take about 50 ms per cycle in the Migen simulator; 32 nodes did not finish a few hundred
cycles in 9 minutes, and building 128 nodes runs out of memory. 128 nodes are verified by the
topology model only.

Every push and pull request runs the tests that cover each feature at a small scale (2 and 4
nodes, 8 nodes for forwarding over 3 links). The longest simulations (8 and 16 nodes with a node
or a cable cut, networks with losses, wide links at scale, throughput of 4 nodes, more Verilator
networks) are nightly tests (`test/nightly.py`): skipped by default, run every night and on
demand by `.github/workflows/nightly.yml`, or locally with `EXIOM_NIGHTLY=1 python3 -m pytest -v`.

Scope: simulation only. No FPGA synthesis, timing closure or hardware test. Links between more
than two nodes are word-level (no PHY model).
