#!/usr/bin/python3
import sys
import struct
import wrapper
import threading
import time
from wrapper import recv_from_any_link, send_to_link, get_switch_mac, get_interface_name
from enum import Enum, auto

# pg 165/281
PORT_PRIORITY = 128
# 200000 cost default pt 100Mb/s
LINK_COST = 200000
MAX_AGE = 40
HELLO_TIME = 2
FORWARD_DELAY = 4
MULTICAST_PPDU_MAC = b'\x01\x80\xc2\x00\x00\x00'
BROADCAST_MAC =  b'\xff\xff\xff\xff\xff\xff'

lock = threading.Lock()


class PortState(Enum):
	BLOCKING = 0
	FORWARDING = 1

class PortRole(Enum):
	DESIGNATED = auto()
	BLOCKING = auto()
	ROOT_PORT = auto()

class Interface:
	def __init__(self, vlan_id: int, state: PortState):
		self.vlan_id = vlan_id
		self.state = state

class STP:
	def __init__(self, my_bid: bytes, root_bid: bytes):
		self.root_cost = 0
		self.my_bid = my_bid
		self.root_bid = root_bid
		self.root_port = -1

def parse_ethernet_header(data):
	# Unpack the header fields from the byte array
	#dest_mac, src_mac, ethertype = struct.unpack('!6s6sH', data[:14])
	dest_mac = data[0:6]
	src_mac = data[6:12]

	# Extract ethertype. Under 802.1Q, this may be the bytes from the VLAN TAG
	ether_type = (data[12] << 8) + data[13]

	vlan_id = -1
	vlan_tci = -1
	# Check for VLAN tag (0x8100 in network byte order is b'\x81\x00')
	if ether_type == 0x8200:
		vlan_tci = int.from_bytes(data[14:16], byteorder='big')
		vlan_id = vlan_tci & 0x0FFF  # extract the 12-bit VLAN ID
		ether_type = (data[16] << 8) + data[17]

	return dest_mac, src_mac, ether_type, vlan_id, vlan_tci

def create_vlan_tag(ext_id, vlan_id) -> bytes:
	# Use EtherType = 8200h for our custom 802.1Q-like protocol.
	# PCP and DEI bits are used to extend the original VID.
	#
	# The ext_id should be the sum of all nibbles in the MAC address of the
	# host attached to the _access_ port. Ignore the overflow in the 4-bit
	# accumulator.
	#
	# NOTE: Include these 4 extensions bits only in the check for unicast
	#       frames. For multicasts, assume that you're dealing with 802.1Q.
	return struct.pack('!H', 0x8200) + \
		   struct.pack('!H', ((ext_id & 0xF) << 12) | (vlan_id & 0x0FFF))

def get_bridge_id(priority: int, mac_address: bytes):
	return struct.pack('!H6s', priority, mac_address)

def get_port_id(port_priority: int, port_number: int) -> int:
	return (port_priority << 8) | (port_number & 0x0FF)

def is_unicast(address: bytes) -> bool:
	return (address[0] & 1) == 0

def compute_vid(address: bytes) -> int:
	s = 0
	for byte in address:
		b1 = byte >> 4
		b2 = (byte << 4) >> 4
		s = s + b1 + b2
	return s & 0xF

def parse_config_file(filename: str, vlan_interfaces: dict) -> int:
	with open(filename, 'r') as f:
		lines = f.readlines()

		priority = int(lines[0])
		for index, line in enumerate(lines[1:]):
			_interface_name, vlan_id = line.split()
			vlan_interfaces[index] = vlan_id
		f.close()
	return priority

def create_hpdu(src_mac: bytes, payload: bytes) -> bytes:
	dst_mac = BROADCAST_MAC
	ethertype = struct.pack('!H', 0x0800)
	return dst_mac + src_mac + ethertype + payload

def send_hpdu_frame(interfaces: dict):
	global switch_mac
	hpdu_frame = create_hpdu(switch_mac, b'\xff')
	hpdu_frame_length = len(hpdu_frame)
	while True:
		for i, vlan_id in interfaces.items():
			if vlan_id == "T":
				send_to_link(i, hpdu_frame_length, hpdu_frame)
		time.sleep(1)

def create_ppdu(src_mac: bytes, ppdu_header: bytes, ppdu_config: bytes) -> bytes:
	# adresa multicast de destinatie conform standardului 802.1D
	dst_mac = MULTICAST_PPDU_MAC
	llc_header = struct.pack('!BBB', 0x42, 0x42, 0x03)
	llc_length = struct.pack('!H', len(ppdu_header) + len(ppdu_config) + len(llc_header))
	return dst_mac + src_mac + llc_length + llc_header + ppdu_header + ppdu_config

def create_ppdu_header(sequence_number: int) -> bytes:
	return struct.pack('!HBBL', 0x0002, 0, 0x80, sequence_number)

def create_ppdu_config(root_bridge_id: bytes, root_path_cost: int, bridge_id: bytes,
					   port_id: int) -> bytes:
	'''
		https://picture.iczhiku.com/resource/eetop/SyiGpsFWqELwKVnM.pdf
		pg 165/281
		tabel cu valorile

		port_id -> 9.2.7 pg 72/281
	'''
	return struct.pack('!B8sL8sHHHHH', 0, root_bridge_id, root_path_cost,
					   bridge_id, port_id, 0, MAX_AGE, HELLO_TIME, FORWARD_DELAY)

def send_ppdu_frame(interfaces: dict, port_roles: dict, bridge_id: bytes):
	global switch_mac, stp_info
	seq_no = 0
	while True:
		for i, vlan_id in interfaces.items():
			if vlan_id == "T" and port_roles[i] == PortRole.DESIGNATED:
				ppdu_header = create_ppdu_header(seq_no)

				port_id = get_port_id(PORT_PRIORITY, i)

				with lock:
					ppdu_config = create_ppdu_config(
						stp_info.root_bid,
						stp_info.root_cost,
						bridge_id,
						port_id
					)
				ppdu = create_ppdu(switch_mac, ppdu_header, ppdu_config)
				send_to_link(i, len(ppdu), ppdu)
				seq_no = (seq_no + 1) % 100
		time.sleep(HELLO_TIME)

def main():
	global switch_mac, stp_info
	# init returns the max interface number. Our interfaces
	# are 0, 1, 2, ..., init_ret value + 1
	switch_id = sys.argv[1]

	num_interfaces = wrapper.init(sys.argv[2:])

	# print("# Starting switch with id {}".format(switch_id), flush=True)
	# print("[INFO] Switch MAC", ':'.join(f'{b:02x}' for b in get_switch_mac()))

	cam_table = dict()
	interfaces = dict()

	switch_mac = get_switch_mac() 
	priority = parse_config_file(f"configs/switch{switch_id}.cfg", interfaces)
	bridge_id = get_bridge_id(priority, switch_mac)


	# Example of running a function on a separate thread.
	t = threading.Thread(target=send_hpdu_frame, args=(interfaces, ))
	t.start()
	
	stp_info = STP(bridge_id, bridge_id)
	port_states = dict()
	port_roles = dict()

	for i, vlan_id in interfaces.items():
		port_states[i] = PortState.FORWARDING
		port_roles[i] = PortRole.DESIGNATED

	t_ppdu = threading.Thread(target=send_ppdu_frame,
							  args=(interfaces, port_roles, bridge_id))

	t_ppdu.start()

	while True:
		# Note that data is of type bytes([...]).
		# b1 = bytes([72, 101, 108, 108, 111])  # "Hello"
		# b2 = bytes([32, 87, 111, 114, 108, 100])  # " World"
		# b3 = b1[0:2] + b[3:4].
		interface, data, length = recv_from_any_link()
		dest_mac, src_mac, ethertype, vlan_id, vlan_tci = parse_ethernet_header(data)

		# Note. Adding a VLAN tag can be as easy as
        # tagged_frame = data[0:12] + create_vlan_tag(5, 10) + data[12:]

		# HPDU
		if dest_mac == BROADCAST_MAC and ethertype == 0x0800 and len(data) == 15 and data[14:15] == b'\xff':
			continue

		# PPDU
		if dest_mac == MULTICAST_PPDU_MAC and len(data) >= 17 and data[14:17] == b'\x42\x42\x03':

			if interfaces[interface] != "T":
				continue

			config = data[25:]
			if len(config) < 31:
				continue

			_, root_bid, root_cost, bid, pid, _, _, _, _ = struct.unpack('!B8sL8sHHHHH', config[:31])

			possible_cost = root_cost + LINK_COST

			my_cost = 0 if stp_info.root_bid == stp_info.my_bid else stp_info.root_cost
			my_adv = (stp_info.root_bid, my_cost, stp_info.my_bid)
			possible_path = (root_bid, possible_cost, bid)

			if possible_path < my_adv:
				with lock:
					stp_info.root_bid = root_bid
					stp_info.root_cost = possible_cost
					stp_info.root_port = interface

			my_cost = 0 if stp_info.root_bid == stp_info.my_bid else stp_info.root_cost

			my_port = get_port_id(PORT_PRIORITY, interface)

			my_adv = (stp_info.root_bid, my_cost, stp_info.my_bid, my_port)
			neigh = (root_bid, root_cost, bid, pid)

			if stp_info.root_port == interface:
				port_roles[interface] = PortRole.ROOT_PORT
				port_states[interface] = PortState.FORWARDING
			elif my_adv < neigh:
				port_roles[interface] = PortRole.DESIGNATED
				port_states[interface] = PortState.FORWARDING
			else:
				port_roles[interface] = PortRole.BLOCKING
				port_states[interface] = PortState.BLOCKING

			continue
		
		if interface in port_states and port_states[interface] == PortState.BLOCKING:
			continue

		# Logica de forwarding

		ext_id = compute_vid(src_mac)
		cam_table[src_mac] = interface
		if vlan_id == -1:
			vlan_id = int(interfaces[interface])
			tagged_frame = data[0:12] + create_vlan_tag(ext_id, vlan_id) + data[12:]
			tagged_length = length + 4
		else:
			tagged_frame = data
			tagged_length = length
			data = data[0:12] + data[16:]
			length = length - 4	

		if is_unicast(dest_mac):
			if dest_mac in cam_table:
				next_hop = cam_table[dest_mac]
				if port_states[next_hop] == PortState.BLOCKING:
					continue

				vlan_id2 = interfaces[next_hop]
				if vlan_id2 == "T":
					send_to_link(next_hop, tagged_length, tagged_frame)
				else:
					if vlan_id != int(vlan_id2):
						continue

					if compute_vid(dest_mac) != vlan_tci >> 12:
						continue

					send_to_link(next_hop, length, data)
			else:
				for i, vlan_id2 in interfaces.items():
					if i == interface:
						continue
					
					if port_states[i] == PortState.BLOCKING:
						continue

					if vlan_id2 == "T":
						send_to_link(i, tagged_length, tagged_frame)
					else:
						if vlan_id != int(vlan_id2):
							continue
						send_to_link(i, length, data)
		else:
			for i, vlan_id2 in interfaces.items():
				if i == interface:
					continue
				if port_states[i] == PortState.BLOCKING:
					continue
				if vlan_id2 == "T":
					send_to_link(i, tagged_length, tagged_frame)
				else:
					if vlan_id != int(vlan_id2):
						continue
					send_to_link(i, length, data)

if __name__ == "__main__":
	main()
