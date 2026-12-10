#
# Copyright (c) 2025-2026 Hesham Almatary
#
# This software/hardware was developed in part by Capabilities Limited,
# lowRISC CIC, Sigil Logic Inc., and Cherified Systems LLC under Advanced
# Research and Invention Agency (ARIA) Contract PR-SGAI-00358, "AI Verified
# Hardware for AI (AIVHAI)".
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
# 2. Redistributions in binary form must reproduce the above copyright
#    notice, this list of conditions and the following disclaimer in the
#    documentation and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.
#
import shutil
import struct
import subprocess
import tempfile
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .disk_image import BuildMtools
from ..config.compilation_targets import CompilationTargets
from ..config.target_info import AbstractProject


@dataclass
class FitImage:
    name: str
    path: Path
    description: str
    type: str
    arch: str = "riscv"
    os: Optional[str] = None
    compression: Optional[str] = None
    load: Optional[int] = None
    entry: Optional[int] = None
    hash_algo: str = "sha256"


@dataclass
class FitConfiguration:
    name: str
    description: str
    kernel: Optional[str] = None
    fdt: Optional[str] = None
    ramdisk: Optional[str] = None
    loadables: Optional[list[str]] = None


class PackageFITImages:
    def _generate_fit_image_node(self, image: FitImage) -> str:
        lines = [
            f"        {image.name} {{",
            f'            description = "{image.description}";',
            f'            data = /incbin/("{image.path}");',
            f'            type = "{image.type}";',
            f'            arch = "{image.arch}";',
        ]

        if image.os is not None:
            lines.append(f'            os = "{image.os}";')

        if image.compression is not None:
            lines.append(f'            compression = "{image.compression}";')

        if image.load is not None:
            lines.append(f"            load = <0x{image.load:x}>;")

        if image.entry is not None:
            lines.append(f"            entry = <0x{image.entry:x}>;")

        lines.extend(
            [
                "            hash-1 {",
                f'                algo = "{image.hash_algo}";',
                "            };",
                "        };",
            ]
        )

        return "\n".join(lines)

    def _generate_fit_configuration_node(
        self,
        configuration: FitConfiguration,
    ) -> str:
        lines = [
            f"        {configuration.name} {{",
            f'            description = "{configuration.description}";',
        ]

        if configuration.kernel is not None:
            lines.append(f'            kernel = "{configuration.kernel}";')

        if configuration.fdt is not None:
            lines.append(f'            fdt = "{configuration.fdt}";')

        if configuration.ramdisk is not None:
            lines.append(f'            ramdisk = "{configuration.ramdisk}";')

        if configuration.loadables is not None:
            loadables = ", ".join(f'"{name}"' for name in configuration.loadables)
            lines.append(f"            loadables = {loadables};")

        lines.append("        };")

        return "\n".join(lines)

    def _generate_fit_its(
        self,
        images: list[FitImage],
        configurations: list[FitConfiguration],
        default_configuration: Optional[str] = None,
    ) -> str:
        if not images:
            raise ValueError("FIT must contain at least one image")

        if not configurations:
            raise ValueError("FIT must contain at least one configuration")

        configuration_names = {configuration.name for configuration in configurations}

        if default_configuration is None:
            default_configuration = configurations[0].name

        if default_configuration not in configuration_names:
            raise ValueError(f"Default configuration {default_configuration!r} does not exist")

        image_nodes = "\n".join(self._generate_fit_image_node(image) for image in images)

        configuration_nodes = "\n".join(
            self._generate_fit_configuration_node(configuration) for configuration in configurations
        )

        return f"""\
/dts-v1/;

/ {{
    description = "FIT Image";
    #address-cells = <1>;

    images {{
{image_nodes}
    }};

    configurations {{
        default = "{default_configuration}";

{configuration_nodes}
    }};
}};
"""

    def generate_fit(
        self,
        *,
        mkimage: Path,
        its_path: Path,
        itb_path: Path,
        images: list[FitImage],
        configurations: list[FitConfiguration],
        default_configuration: Optional[str] = None,
        alignment: int = 16,
    ) -> None:
        its_file = self._generate_fit_its(
            images=images, configurations=configurations, default_configuration=default_configuration
        )

        print(its_file)

        if self.config.pretend:
            return

        its_path.write_text(its_file)

        subprocess.run(
            [
                str(mkimage),
                "-E",
                "-B",
                str(hex(alignment)),
                "-f",
                str(its_path),
                str(itb_path),
            ],
            check=True,
        )


class PackageRISCVDiskImage(AbstractProject):
    """Build a GPT disk image with a raw boot payload and a FAT32 FIT partition."""

    SECTOR_SIZE = 512
    MIB = 1024 * 1024
    SECTORS_PER_MIB = MIB // SECTOR_SIZE

    GPT_ENTRY_COUNT = 128
    GPT_ENTRY_SIZE = 128
    GPT_ENTRY_NAME_SIZE = 72
    GPT_ENTRY_ARRAY_SIZE = GPT_ENTRY_COUNT * GPT_ENTRY_SIZE
    GPT_ENTRY_ARRAY_SECTORS = GPT_ENTRY_ARRAY_SIZE // SECTOR_SIZE
    GPT_HEADER_SIZE = 92
    GPT_FIRST_PARTITION_LBA = 2048

    # sgdisk type code 3000: ONIE Boot.
    GPT_TYPE_ONIE_BOOT = uuid.UUID("7412f7d5-a156-4b13-81dc-867174929325")

    # sgdisk type code EF00: EFI System Partition.
    GPT_TYPE_EFI_SYSTEM = uuid.UUID("c12a7328-f81f-11d2-ba4b-00a0c93ec93b")

    @staticmethod
    def next_power_of_two(size: int) -> int:
        """Return the smallest power of two greater than or equal to ``size``."""
        if size < 0:
            raise ValueError("size must be non-negative")
        if size <= 1:
            return 1
        return 1 << (size - 1).bit_length()

    @staticmethod
    def round_up(size: int, alignment: int) -> int:
        """Round ``size`` up to a multiple of ``alignment``."""
        if size < 0:
            raise ValueError("size must be non-negative")
        if alignment <= 0:
            raise ValueError("alignment must be positive")
        return ((size + alignment - 1) // alignment) * alignment

    @classmethod
    def _make_gpt_entry(
        cls,
        type_guid: uuid.UUID,
        name: str,
        start_lba: int,
        end_lba: int,
    ) -> bytes:
        """Build one GPT partition entry."""
        name_bytes = name.encode("utf-16le")
        if len(name_bytes) > cls.GPT_ENTRY_NAME_SIZE:
            raise ValueError(f"GPT partition name is too long: {name!r}")

        name_bytes = name_bytes.ljust(cls.GPT_ENTRY_NAME_SIZE, b"\0")

        # GPT entry: type GUID (16 B), unique GUID (16 B), start/end LBA (u64),
        # attributes (u64), and UTF-16LE name (72 B); total size is 128 bytes.
        return struct.pack(
            "<16s16sQQQ72s",
            type_guid.bytes_le,
            uuid.uuid4().bytes_le,
            start_lba,
            end_lba,
            0,  # partition attributes
            name_bytes,
        )

    @classmethod
    def _make_gpt_header(
        cls,
        *,
        current_lba: int,
        backup_lba: int,
        first_usable_lba: int,
        last_usable_lba: int,
        disk_guid: uuid.UUID,
        entries_lba: int,
        entries_crc32: int,
    ) -> bytes:
        """Build a 512-byte GPT header block with a valid header CRC."""
        header = bytearray(cls.SECTOR_SIZE)

        # GPT header: signature (8 B), revision/size/header CRC/reserved (u32),
        # current/backup/first/last LBA (u64), disk GUID (16 B), then the
        # partition-entry LBA (u64), entry count/size, and entry-array CRC (u32).
        struct.pack_into(
            "<8sIIIIQQQQ16sQIII",
            header,
            0,
            b"EFI PART",
            0x00010000,  # GPT revision 1.0
            cls.GPT_HEADER_SIZE,
            0,  # header CRC, filled in below
            0,  # reserved
            current_lba,
            backup_lba,
            first_usable_lba,
            last_usable_lba,
            disk_guid.bytes_le,
            entries_lba,
            cls.GPT_ENTRY_COUNT,
            cls.GPT_ENTRY_SIZE,
            entries_crc32,
        )

        crc32 = zlib.crc32(header[: cls.GPT_HEADER_SIZE]) & 0xFFFFFFFF
        struct.pack_into("<I", header, 16, crc32)
        return bytes(header)

    def _write_gpt(
        self,
        disk,
        *,
        total_sectors: int,
        part1_start_lba: int,
        part1_sectors: int,
        part2_start_lba: int,
        part2_sectors: int,
    ) -> None:
        """Write the protective MBR and primary and backup GPT structures."""
        backup_header_lba = total_sectors - 1
        backup_entries_lba = backup_header_lba - self.GPT_ENTRY_ARRAY_SECTORS
        first_usable_lba = 2 + self.GPT_ENTRY_ARRAY_SECTORS
        last_usable_lba = backup_entries_lba - 1

        if part1_sectors <= 0 or part2_sectors <= 0:
            raise ValueError("Partition sizes must be positive")

        part1_end_lba = part1_start_lba + part1_sectors - 1
        part2_end_lba = part2_start_lba + part2_sectors - 1

        if part1_start_lba < first_usable_lba:
            raise ValueError("Partition 1 overlaps the primary GPT metadata")
        if part2_start_lba <= part1_end_lba:
            raise ValueError("Partitions overlap")
        if part2_end_lba > last_usable_lba:
            raise ValueError("Partition 2 overlaps the backup GPT metadata")

        entries = bytearray(self.GPT_ENTRY_ARRAY_SIZE)
        entries[0 : self.GPT_ENTRY_SIZE] = self._make_gpt_entry(
            self.GPT_TYPE_ONIE_BOOT,
            "Boot payload",
            part1_start_lba,
            part1_end_lba,
        )
        entries[self.GPT_ENTRY_SIZE : 2 * self.GPT_ENTRY_SIZE] = self._make_gpt_entry(
            self.GPT_TYPE_EFI_SYSTEM,
            "FIT",
            part2_start_lba,
            part2_end_lba,
        )

        entries_crc32 = zlib.crc32(entries) & 0xFFFFFFFF
        disk_guid = uuid.uuid4()

        # Protective MBR: one 0xEE entry covering the GPT disk.
        mbr = bytearray(self.SECTOR_SIZE)
        struct.pack_into(
            "<B3sB3sII",
            mbr,
            446,
            0,  # boot indicator
            b"\x00\x02\x00",  # starting CHS
            0xEE,  # protective GPT type
            b"\xff\xff\xff",  # ending CHS
            1,  # starting LBA
            min(total_sectors - 1, 0xFFFFFFFF),
        )
        mbr[510:512] = b"\x55\xaa"

        disk.seek(0)
        disk.write(mbr)

        disk.seek(2 * self.SECTOR_SIZE)
        disk.write(entries)

        disk.seek(backup_entries_lba * self.SECTOR_SIZE)
        disk.write(entries)

        disk.seek(self.SECTOR_SIZE)
        disk.write(
            self._make_gpt_header(
                current_lba=1,
                backup_lba=backup_header_lba,
                first_usable_lba=first_usable_lba,
                last_usable_lba=last_usable_lba,
                disk_guid=disk_guid,
                entries_lba=2,
                entries_crc32=entries_crc32,
            )
        )

        disk.seek(backup_header_lba * self.SECTOR_SIZE)
        disk.write(
            self._make_gpt_header(
                current_lba=backup_header_lba,
                backup_lba=1,
                first_usable_lba=first_usable_lba,
                last_usable_lba=last_usable_lba,
                disk_guid=disk_guid,
                entries_lba=backup_entries_lba,
                entries_crc32=entries_crc32,
            )
        )

    @staticmethod
    def _copy_file_at(
        disk,
        source: Path,
        offset: int,
        capacity: int,
    ) -> None:
        """Copy a file into the image at ``offset``, checking partition capacity."""
        if source.stat().st_size > capacity:
            raise ValueError(f"{source} does not fit in its partition")

        disk.seek(offset)
        with source.open("rb") as src:
            shutil.copyfileobj(src, disk)

    def gen_diskimage(
        self,
        output_image_name,
        *,
        boot_payload=None,
        fit_image=None,
        output_dir=None,
    ):
        """Create a GPT disk image with a raw boot payload and FAT32 FIT filesystem.

        Partition 1 contains raw boot-stage data selected for the target boot
        flow. It may contain U-Boot, OpenSBI, or another firmware payload.
        Partition 2 contains a FAT32 filesystem with ``fitImage.itb`` at its
        root. The FIT image may contain the OS kernel and other boot components
        required by the selected boot flow. The disk image can be written to an
        SD card or attached to QEMU.
        """
        if self.config.pretend:
            return

        if boot_payload is None or fit_image is None or output_dir is None:
            raise ValueError("boot_payload, fit_image, and output_dir are required")

        boot_payload = Path(boot_payload)
        fit_image = Path(fit_image)
        output_dir = Path(output_dir)

        if not boot_payload.is_file():
            raise FileNotFoundError(f"Boot payload not found: {boot_payload}")
        if not fit_image.is_file():
            raise FileNotFoundError(f"FIT image not found: {fit_image}")

        output_dir.mkdir(parents=True, exist_ok=True)
        img = output_dir / output_image_name
        img.parent.mkdir(parents=True, exist_ok=True)

        mtools = BuildMtools.get_instance(
            self,
            cross_target=CompilationTargets.NATIVE,
        )
        mtools_bin = mtools.install_dir / "bin"
        mformat = mtools_bin / "mformat"
        mcopy = mtools_bin / "mcopy"

        if not mformat.is_file() or not mcopy.is_file():
            self.fatal("Build mtools first: `cheribuild.py mtools`")

        # Use whole-MiB partitions and allow at least 32 MiB for FAT32.
        part1_mib = max(
            1,
            self.round_up(boot_payload.stat().st_size, self.MIB) // self.MIB,
        )
        part2_mib = max(
            32,
            self.round_up(fit_image.stat().st_size, self.MIB) // self.MIB,
        )

        part1_start_lba = self.GPT_FIRST_PARTITION_LBA
        part1_sectors = part1_mib * self.SECTORS_PER_MIB
        part2_start_lba = part1_start_lba + part1_sectors
        part2_sectors = part2_mib * self.SECTORS_PER_MIB

        part1_offset = part1_start_lba * self.SECTOR_SIZE
        part1_capacity = part1_sectors * self.SECTOR_SIZE
        part2_offset = part2_start_lba * self.SECTOR_SIZE
        part2_capacity = part2_sectors * self.SECTOR_SIZE

        if boot_payload.stat().st_size > part1_capacity:
            raise ValueError("Boot payload does not fit in partition 1")

        # Keep space for GPT metadata and align the total image size to MiB.
        img_mib = self.next_power_of_two(
            1 + part1_mib + part2_mib + 1,
        )
        total_sectors = img_mib * self.SECTORS_PER_MIB

        # Format a separate image so mtools cannot overwrite the backup GPT.
        with tempfile.TemporaryDirectory(dir=img.parent) as temp_dir:
            fat_image = Path(temp_dir) / "fit-partition.img"
            with fat_image.open("wb") as fat:
                fat.truncate(part2_capacity)

            subprocess.run(
                [
                    mformat,
                    "-i",
                    fat_image,
                    "-F",  # FAT32
                    "-H",
                    str(part2_start_lba),
                    "::",
                ],
                check=True,
            )
            subprocess.run(
                [
                    mcopy,
                    "-i",
                    fat_image,
                    fit_image,
                    "::/fitImage.itb",
                ],
                check=True,
            )

            with img.open("w+b") as disk:
                disk.truncate(total_sectors * self.SECTOR_SIZE)
                self._write_gpt(
                    disk,
                    total_sectors=total_sectors,
                    part1_start_lba=part1_start_lba,
                    part1_sectors=part1_sectors,
                    part2_start_lba=part2_start_lba,
                    part2_sectors=part2_sectors,
                )
                self._copy_file_at(
                    disk,
                    boot_payload,
                    part1_offset,
                    part1_capacity,
                )
                self._copy_file_at(
                    disk,
                    fat_image,
                    part2_offset,
                    part2_capacity,
                )

        print(f"""
Generated GPT disk image:

  {img}

SD card use:

  Replace /dev/<sd-card-device> with the correct SD card device and run:

  sudo dd if={img} of=/dev/<sd-card-device> bs=4M status=progress conv=fsync

QEMU use:

  Attach the image as a raw virtio block device. U-Boot must support virtio,
  GPT, and FAT, then load fitImage.itb from partition 2.

TFTP use:

  Copy {fit_image} to <tftp-root>/fitImage.itb.

  U-Boot expects fitImage.itb in the TFTP server root.
""")
