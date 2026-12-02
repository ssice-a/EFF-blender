"""DDS container parsing and BCn payload contract tests."""
import hashlib
import struct
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eiem_texture_compression import (
    compress_rgba, parse_source_dds, rgba_pixels_top_down, target_format,
    texture_metadata, unpack_dds,
)


def dds_fixture(width, height, mip_count, fmt, payload, alpha_mode=0):
    data = bytearray(148)
    data[:4] = b'DDS '
    struct.pack_into('<7I', data, 4, 124, 0x2100F, height, width, 0, 0, mip_count)
    struct.pack_into('<3I', data, 76, 32, 4, int.from_bytes(b'DX10', 'little'))
    struct.pack_into('<5I', data, 128, fmt, 3, 0, 1, alpha_mode)
    data.extend(payload)
    return bytes(data)


class TextureCompressionTests(unittest.TestCase):
    def test_png_pixels_keep_top_down_row_order_for_standard_dds(self):
        from PIL import Image

        image = Image.new('RGBA', (1, 2))
        image.putdata([(255, 0, 0, 255), (0, 0, 255, 255)])
        self.assertEqual(rgba_pixels_top_down(image), bytes((
            255, 0, 0, 255,
            0, 0, 255, 255,
        )))

    def test_source_dds_returns_existing_mip_payload_without_reencoding(self):
        payload = bytes(range(80))
        parsed = parse_source_dds(dds_fixture(5, 7, 2, 99, payload))
        self.assertEqual((parsed['width'], parsed['height'], parsed['mipCount']), (5, 7, 2))
        self.assertEqual((parsed['format'], parsed['formatId']), ('BC7', 25))
        self.assertEqual(parsed['pixels'], payload)

    def test_photoshop_2d_depth_one_preserves_mip_payload(self):
        data = bytearray(dds_fixture(4, 4, 1, 98, bytes(range(16))))
        struct.pack_into('<I', data, 24, 1)
        self.assertEqual(parse_source_dds(data)['pixels'], bytes(range(16)))

    def test_rejects_volume_cube_and_array_dds(self):
        for offset, value in ((24, 2), (8, 0x82100F), (112, 0x200000),
                              (112, 0x200), (132, 4), (140, 2)):
            with self.subTest(offset=offset, value=value):
                data = bytearray(dds_fixture(4, 4, 1, 98, bytes(16)))
                struct.pack_into('<I', data, offset, value)
                with self.assertRaises(ValueError):
                    parse_source_dds(data)

    def test_color_space_selects_bc7_variant_without_changing_unity_format(self):
        srgb = target_format('RGBA32', 1)
        linear = target_format('RGBA32', 0)
        self.assertEqual((srgb['unity'], srgb['dxgi'], srgb['dxgi_id']),
                         (25, 'BC7_UNORM_SRGB', 99))
        self.assertEqual((linear['unity'], linear['dxgi'], linear['dxgi_id']),
                         (25, 'BC7_UNORM', 98))

    def test_one_row_ramp_keeps_dimensions_and_mips_as_rgba(self):
        commands = []
        decoded = bytes((128, 64, 32, 255)) * 511

        def fake_texconv(command, **_kwargs):
            commands.append(command)
            output = Path(command[command.index('-o') + 1]) / 'source.dds'
            output.write_bytes(dds_fixture(256, 1, 9, 28, decoded))
            return SimpleNamespace(returncode=0, stderr='', stdout='')

        with patch('eiem_texture_compression.subprocess.run', side_effect=fake_texconv):
            result = compress_rgba(decoded[:1024], 256, 1, True, 'BC7', 0,
                                   'texconv.exe', flip_y=False)
        self.assertIn('R8G8B8A8_UNORM', commands[0])
        self.assertEqual((result['width'], result['height'], result['mipCount'],
                          result['formatId'], result['pixels']), (256, 1, 9, 4, decoded))

    def test_compression_marks_srgb_png_input_only_for_srgb_output(self):
        commands = []

        def fake_texconv(command, **_kwargs):
            commands.append(command)
            output = Path(command[command.index('-o') + 1]) / 'source.dds'
            dxgi = 99 if 'BC7_UNORM_SRGB' in command else 98
            output.write_bytes(dds_fixture(4, 4, 1, dxgi, bytes(16)))
            return SimpleNamespace(returncode=0, stderr='', stdout='')

        with patch('eiem_texture_compression.subprocess.run', side_effect=fake_texconv):
            for color_space in (1, 0):
                compress_rgba(bytes((128, 64, 32, 255)) * 16, 4, 4, False,
                              'RGBA32', color_space, 'texconv.exe', flip_y=False)

        self.assertIn('--srgb-in', commands[0])
        self.assertNotIn('--srgb-in', commands[1])
        self.assertEqual(commands[0][commands[0].index('-bc') + 1], 'q')
        self.assertEqual(commands[1][commands[1].index('-bc') + 1], 'q')

    def test_compressor_applies_native_row_order_only_when_requested(self):
        from PIL import Image

        source_rows = bytes((255, 0, 0, 255, 0, 0, 255, 255))
        observed = []

        def fake_texconv(command, **_kwargs):
            source = Path(command[-1])
            with Image.open(source) as image:
                observed.append(image.convert('RGBA').tobytes())
            output = Path(command[command.index('-o') + 1]) / 'source.dds'
            output.write_bytes(dds_fixture(1, 2, 1, 28, bytes(8)))
            return SimpleNamespace(returncode=0, stderr='', stdout='')

        with patch('eiem_texture_compression.subprocess.run', side_effect=fake_texconv):
            compress_rgba(source_rows, 1, 2, False, 'RGBA32', 0,
                          'texconv.exe', flip_y=True)
            compress_rgba(source_rows, 1, 2, False, 'RGBA32', 0,
                          'texconv.exe', flip_y=False)

        flipped = source_rows[4:] + source_rows[:4]
        self.assertEqual(observed, [flipped, source_rows])

    def test_bc5_compression_does_not_use_the_bc7_quick_mode(self):
        commands = []

        def fake_texconv(command, **_kwargs):
            commands.append(command)
            output = Path(command[command.index('-o') + 1]) / 'source.dds'
            output.write_bytes(dds_fixture(4, 4, 1, 83, bytes(16)))
            return SimpleNamespace(returncode=0, stderr='', stdout='')

        with patch('eiem_texture_compression.subprocess.run', side_effect=fake_texconv):
            compress_rgba(bytes((128, 64, 32, 255)) * 16, 4, 4, False,
                          'BC5', 0, 'texconv.exe', flip_y=False)

        self.assertNotIn('-bc', commands[0])

    def test_bc5_source_format_is_preserved_for_linear_normal_maps(self):
        bc5 = target_format('BC5', 0)
        self.assertEqual((bc5['unity'], bc5['dxgi'], bc5['dxgi_id']),
                         (27, 'BC5_UNORM', 83))

    def test_dds_header_is_removed_and_odd_mips_are_checked_by_block_extent(self):
        target = target_format('RGBA32', 0)
        # 5x7, 2x3, 1x1 each occupy one or four 4x4 blocks in BC7.
        payload = bytes(range(96))
        dds = dds_fixture(5, 7, 3, 98, payload)
        self.assertEqual(unpack_dds(dds, 5, 7, 3, target), payload)
        opaque_dds = dds_fixture(5, 7, 3, 98, payload, alpha_mode=3)
        self.assertEqual(unpack_dds(opaque_dds, 5, 7, 3, target), payload)

    def test_rejects_reserved_dds_alpha_mode(self):
        target = target_format('RGBA32', 0)
        with self.assertRaisesRegex(ValueError, '元数据'):
            unpack_dds(dds_fixture(4, 4, 1, 98, bytes(16), alpha_mode=5), 4, 4, 1, target)

    def test_rejects_wrong_srgb_dxgi_format_and_wrong_mip_extent(self):
        target = target_format('RGBA32', 1)
        payload = bytes(48)
        with self.assertRaisesRegex(ValueError, '元数据'):
            unpack_dds(dds_fixture(4, 2, 3, 98, payload), 4, 2, 3, target)
        with self.assertRaisesRegex(ValueError, '数据长度'):
            unpack_dds(dds_fixture(4, 2, 3, 99, payload[:-1]), 4, 2, 3, target)

    def test_texture_resource_metadata_preserves_uncompressed_source_pixel_hash(self):
        digest = hashlib.sha256(b'authored base image').hexdigest().upper()
        metadata = struct.pack('<5I', 2, 256, 128, 25, 9) + bytes.fromhex(digest)
        self.assertEqual(texture_metadata({'blocks': {'@texture': metadata}}),
                         {'format': 'BC7', 'sourcePixelsHash': digest})


if __name__ == '__main__':
    unittest.main()
