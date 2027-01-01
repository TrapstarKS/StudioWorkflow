"""Install verified native tools in the setup virtual environment."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zlib

from . import __version__

TOOLS = ("studioworkflow-tc", "play_test", "rbx_query", "luau_check")
# A package may leave these out: the Python bridge does their work. A manifest that lists one makes it required.
OPTIONAL = ("sw_core",)
LIMIT = 128 * 1024 * 1024
DOWNLOAD_SECONDS = 300
MEMBER_LIMIT = 256 * 1024 * 1024
TOTAL_LIMIT = 512 * 1024 * 1024
READ_BYTES = 8 * 1024 * 1024
_PROBING = threading.Lock()
MANIFEST_ENV = "STUDIOWORKFLOW_PREBUILT_MANIFEST"
PIN_ENV = "STUDIOWORKFLOW_PREBUILT_MANIFEST_SHA256"
ZIP_ENV = "STUDIOWORKFLOW_PREBUILT_ZIP"
# Built on another system, and not confirmed on their own yet. Setup says so.
UNPROVEN = ("macos-arm64", "macos-x64")
# In a tools folder: this system does not start them, so installed() answers as if there were none.
REFUSED = "does-not-start.txt"


def tool_names(target, tools=TOOLS):
    return tuple(name + ".exe" for name in tools) if target == "windows-x64" else tuple(tools)


@dataclass(frozen=True)
class Manifest:
    version: str
    target: str
    sha256: str
    files: dict[str, str] | None

    @property
    def names(self):
        files = self.files if isinstance(self.files, dict) else {}
        return tool_names(self.target) + tuple(n for n in tool_names(self.target, OPTIONAL) if n in files)

    @property
    def asset(self):
        return f"StudioWorkflow-{self.target}.zip"

    @property
    def url(self):
        return f"https://github.com/TrapstarKS/StudioWorkflow/releases/download/v{self.version}/{self.asset}"


# This release pinned only the ZIP. Derive its file checksums during verified extraction.
WINDOWS_110 = Manifest("1.1.0", "windows-x64",
                       "1b78b3208612f1407044abee3f2eed6faace0c2ea7465df4e053eb5ea815d024", None)
WINDOWS_120 = Manifest("1.2.0", "windows-x64",
                       "095e47f9f0e1d94b5fc9fab606813bda18c478a030250e50b7a56585b7c41725", {
                           "luau_check.exe": "4a5f00bea6af14a26c698cb9552962576b2a6d3499c072d9f018f0009e4c6c80",
                           "play_test.exe": "9b2d32b7f7bee230c81d674b69ad370d756eb744a9aae99f04c061c8cffcfd49",
                           "rbx_query.exe": "a23bcd7e77565e37a65d314448979fc405f3ea4c4006b4e2654b2c885fc43f9a",
                           "studioworkflow-tc.exe": "a8a2e832bf3ff91bfa7d0fd0eaf368f7f0aafeadb926ccb6236c4e7fe12ae1b8",
                       })
WINDOWS_130 = Manifest("1.3.0", "windows-x64",
                       "8e68a68717c8944b368f41d878fcfe80511b3d9dfde341c132041a648d823c7d", {
                           "luau_check.exe": "7f5fbae28aaa82563bbc56c76aab7446f0283f1832ef6fc1b62a54025f91e3c1",
                           "play_test.exe": "411097110b05c2dc1113cca3edfda9342d0022a6ece2a45355ba8b014cb8b129",
                           "rbx_query.exe": "ad7b196b1c435b404ed1bce4f5a3664d736e88bb5ef641e7eea430b8f6aa975a",
                           "studioworkflow-tc.exe": "6512d0af26697d1f85f22a992dc3161aa3979e414cfe4f5022d2ec49fd339c5f",
                       })
WINDOWS_140 = Manifest("1.4.0", "windows-x64",
                       "5cb102279742fce0b9102daa3d6db96694b8de3eef8a6c859232dfc1bd1eacdc", {
                           "luau_check.exe": "7f5fbae28aaa82563bbc56c76aab7446f0283f1832ef6fc1b62a54025f91e3c1",
                           "play_test.exe": "22248cb63253538695f110691199e3c6ccee81da671e55e04bf01601db2ffe81",
                           "rbx_query.exe": "ad7b196b1c435b404ed1bce4f5a3664d736e88bb5ef641e7eea430b8f6aa975a",
                           "studioworkflow-tc.exe": "f8222545e0baeb6d2f583ccdf8fa52c50e66a0946597496fef94675750ced753",
                       })
WINDOWS_150 = Manifest("1.5.0", "windows-x64",
                       "3879222c942f4317bab775503115af83d0458d81ae5a99036152b7fb85d41bab", {
                           "luau_check.exe": "7f5fbae28aaa82563bbc56c76aab7446f0283f1832ef6fc1b62a54025f91e3c1",
                           "play_test.exe": "1e25f8eab56ae50e017953ee99c14a6dfd9a6165905af7de043117d9f7809625",
                           "rbx_query.exe": "ad7b196b1c435b404ed1bce4f5a3664d736e88bb5ef641e7eea430b8f6aa975a",
                           "studioworkflow-tc.exe": "afeecaffc321ecafbf9a3bfc3e9aa75b2116c16a81b30c92f3c82d03e80ddecf",
                       })
WINDOWS_160 = Manifest("1.6.0", "windows-x64",
                       "19c341fc9d9227b7548754f1483815f194aefa4238b75a6ea472d7e87fcca38b", {
                           "luau_check.exe": "46c03749d0d1f1f2e195dc7612751c83850cf18428a1cfa8d87ada9f033a223f",
                           "play_test.exe": "7ae5809458038b2cdd7a809c2ef6fbe0d706c33fcf0c0b57c93dacc967ca1f7f",
                           "rbx_query.exe": "5569d8e34acde4588d192ce2d1f17d0970986691dc63f1667fde316c68e4cacb",
                           "studioworkflow-tc.exe": "85a8226756170af3a658dad790a53fbe9b91d06115cd8041090bf1921e7e6ba3",
                       })
WINDOWS_161 = Manifest("1.6.1", "windows-x64",
                       "d529d29834b1d7d98494932b0f27a8d2dc7a2301b5db72fe2a3e6a18a1660de1", {
                           "luau_check.exe": "7102c7766c7969d33718a74c0753ae0791ccaa8974715b2fd8067a2f45df3459",
                           "play_test.exe": "2025dfcb57ed9b5b04d23a231005a5101a00ebac68905f5466ee952b80bc0f18",
                           "rbx_query.exe": "4ccf3b7a9faa7e906699c08d8f43000d599968caceb02186474f7821253a38ad",
                           "studioworkflow-tc.exe": "821838d606971cbed6f653894827d80956db53e8e420edbe48ca504dd486e63f",
                       })
WINDOWS_170 = Manifest("1.7.0", "windows-x64",
                       "4105cda5052b15c331bff557e4ac44a0c3e7be04e3a4ece2bfa61b59bb1dff51", {
                           "luau_check.exe": "ada71e13d5193867205717ce2dc18ddc5a18b9fc21dcc8dc7e281221b4a25259",
                           "play_test.exe": "398ab18c4d4d21de7a96664fe921713b3cfb2d19799b32d9662c0bfe8008eb13",
                           "rbx_query.exe": "0c36411ead86a042f01c996f8e08b66f39f9b8c97b504eab2093953db4c1bab8",
                           "studioworkflow-tc.exe": "efd8cc38fce2d258c82232c4b378de636942bda22d360405826ba62e60f20b2d",
                       })
WINDOWS_171 = Manifest("1.7.1", "windows-x64",
                       "66e914389d61f57df17aec8daa38da0ba9ac2b930cc10dbac6dd47c0e9d7a051", {
                           "luau_check.exe": "e8b408966e887e0f2107b1f2263f632e09446a2029a323081c070f8b2d8bbe39",
                           "play_test.exe": "613f2f9a9c29b474f4b73dd8d5060619d157c90b4b0256f988e14a9b1711bddb",
                           "rbx_query.exe": "881d5c9a1a60f14ca5bdd8a6e9979fa10821c0e1ef06af00769903883a7757b4",
                           "studioworkflow-tc.exe": "2fdb68fa721536d23f7859cad7924ad20f3b25bc8186f67040ce0c43564504b3",
                       })
WINDOWS_172 = Manifest("1.7.2", "windows-x64",
                       "4f377d89292024488f01c069ce7b206ff058ac3dc8501ec73974c51bde4c7548", {
                           "luau_check.exe": "a5a38c5f289f26b067e6dc4179b24d15ed96f79ebe26d8c698bf7f890198b40d",
                           "play_test.exe": "11fab1486b5788af68abb4a75fd6a9acc21206f76134a04a7e89ea56958a4175",
                           "rbx_query.exe": "a3179913f8e7b87e4127c1f1d4b7e2a61efe18914774235f72954b71a89d2718",
                           "studioworkflow-tc.exe": "0f9e56c74c98eaac32e4ac3993225cde5e4fdf1d22c328aa382ee994cf941c46",
                       })
WINDOWS_180 = Manifest("1.8.0", "windows-x64",
                       "77c3d8a8ebd147708d01a91293911c10a2dec34a8b4d1544d02c5b257b8b9ebe", {
                           "luau_check.exe": "32f1d232d6c9001106fa43cd3ebd5e1449e338d574c2c7ce1ddc950c85f425d3",
                           "play_test.exe": "9fab17c2e35c9ca09c3552957f558e1109d572431413215bcc923cd98cb94170",
                           "rbx_query.exe": "58971e8670167e1ef640dc9931575ad449c208401b72f8510af0122fadfc0fb9",
                           "studioworkflow-tc.exe": "fd37e93eb3499d608d430d3222417ad549af066ed00c5f239ab411924b418a78",
                       })
WINDOWS_181 = Manifest("1.8.1", "windows-x64",
                       "714de1066ef1cecd7dec40eaba50667800a8416cba32097487ec103e036d8c88", {
                           "luau_check.exe": "54724e9f4617259ee4593dbb141455a5ddb4494a5681f65d70225cc788d42599",
                           "play_test.exe": "4751ac3202584e48a61abe32c7d8b9da1e9e24bc89f4f89dd60793c94fc6a167",
                           "rbx_query.exe": "1f80a718e9316ba21fdd0c9f86bb3e76335f03f60d8125c01a04fe1cbd672ffa",
                           "studioworkflow-tc.exe": "c9f5e840e383ecb90a5c0a5e1022e388757c50175721fab60d51ffda746981a9",
                       })
LINUX_181 = Manifest("1.8.1", "linux-x64",
                     "8741f993126ce495c8e95d8335dc28f9a6b7b790e96a10282feb64adfac396fa", {
                         "luau_check": "c3f7e13f98c5e44d8e609f9b22ce9d65ea86c98c3c0d2837d1e4997f56069d76",
                         "play_test": "69ea9df6fa409b7883e67e26ff4523f77d64894f41c588d8e3ff32ea53246903",
                         "rbx_query": "2a767b75b4ade1fdf49f5562a7ad86f4b65e233447026ad431f87a227bb175ae",
                         "studioworkflow-tc": "0c636fcc4fa1e5ae523d68933de6269d3301843bf58d9d8aa4d18ed4e755c631",
                     })
MACOS_ARM64_181 = Manifest("1.8.1", "macos-arm64",
                           "cd76f8ffb432e27e29fa7a651df62a611cda3d6f41f2cf2d62fddaf4afaba02c", {
                               "luau_check": "d986fbc7d43ae3895e2b9e567e78e0bc1e2060d45c322c9c9ca7da1094bf2706",
                               "play_test": "74c46a84fa60d1c3869667c9dc0bebd409547f1673422cdf1ddba8af4c096018",
                               "rbx_query": "b9584e3bbd2382314d0247b3de63bdb7f7e248a0baec1c2f080bc6f7c86e0a5d",
                               "studioworkflow-tc": "d3e90286529d4faecfea3af6ead650f4f744a43b7a810e815454c912461e4817",
                           })
WINDOWS_182 = Manifest("1.8.2", "windows-x64",
                       "483638a93b321afc255217fec0eee1fb8c1a415cb1092139b1116a8561864a96", {
                           "luau_check.exe": "01cca62336df95789e3383a1984eae0fc660cc347cfb14001d65e3ca995a797a",
                           "play_test.exe": "94a1f0a2ac66d4967266fc361949a37abda5a97e7d0710b5ed3fd89c4bbd18f1",
                           "rbx_query.exe": "3c7ff5d3f15bfebb3bb5e82da66f4fc84ac5485b6c5ab460235d08180bf4a464",
                           "studioworkflow-tc.exe": "34e68a73e1206cd1605fdefcb65fcc8a58faf8a8887401013f1925bbeca22d93",
                       })
LINUX_182 = Manifest("1.8.2", "linux-x64",
                     "81d426cb72fcd6e8366e786a364dbaac18b04f52ec5a772e5c8edc9f08ec22ae", {
                         "luau_check": "c3f7e13f98c5e44d8e609f9b22ce9d65ea86c98c3c0d2837d1e4997f56069d76",
                         "play_test": "6459e7619084aa86f2f30e6b0b670bf648b95b98c5bf30ddb10cac0aeef7ec8f",
                         "rbx_query": "465f9655b77ea78b525b1981c318236d10c2d6aa5c3a06536f0c483b908e0dbc",
                         "studioworkflow-tc": "ad8fb9c5a40cff49f44ad490c48ca48a5c041b51ce30b7325b83d4654ec270b5",
                     })
MACOS_ARM64_182 = Manifest("1.8.2", "macos-arm64",
                           "ae5e69f2cbb3250c7f70f6d4c190d7b43dd4082e310609a1c81e84000564320d", {
                               "luau_check": "f45de4c641def64a58a2d93be9f08de42e263e0f9132d48840fa28e459923679",
                               "play_test": "305918b9c428b9d124e35eab940d586218ccf3b882b32c88e3dd2f5b58310862",
                               "rbx_query": "98ddd4486ba2d254a4f06b6a21e6939d74a1a3ae38d3e81f6130855408b9949f",
                               "studioworkflow-tc": "b9f177303b417104b89613b2974ed3f2d251df7a5a5cf80980af90814773a0a9",
                           })
WINDOWS_183 = Manifest("1.8.3", "windows-x64",
                       "c8472b5d90541ba7a92cc329c02e30e4cc00d1209a28420f08717c3c24d3d1e1", {
                           "luau_check.exe": "2b00c3db6d212696c657e17dafa1a4c46e4135738cf90cb8f7be9f7437fce35a",
                           "play_test.exe": "52074573ec5eae6efd24c83f8a6a926dbdd67d33d7c6d2efced1a478d7d57c3c",
                           "rbx_query.exe": "1334d7a8df1c730b8d7383624aa4ff0e3ac63f08d263f75117c1c221d3456b9f",
                           "studioworkflow-tc.exe": "a487544ab2f8cb025f5f340fcd08655de3fa3669b0945d412bfc501a662a4034",
                       })
LINUX_183 = Manifest("1.8.3", "linux-x64",
                     "8455dd57a2a6ec2485923d70c0012a394cbad3f7292bca27920ddc687014eb5f", {
                         "luau_check": "c3f7e13f98c5e44d8e609f9b22ce9d65ea86c98c3c0d2837d1e4997f56069d76",
                         "play_test": "24051fde4a8a717244103b5d90fd684ec02fa33edfa9a9dc4c34c42408bf0e94",
                         "rbx_query": "454050116359053b3e1173671c52d8458f49b921f527efd50beda6cb0da2e942",
                         "studioworkflow-tc": "9d7bc647d141b9417a44cc60819ea73bb96d9fa8902142e4587db2dc6c6e03df",
                     })
MACOS_ARM64_183 = Manifest("1.8.3", "macos-arm64",
                           "f31209b76c3ee9346c34815e82f7725688f52b014ab21183d9cafdc4123e15a2", {
                               "luau_check": "9e4199a9bea8ff9aaf4805af7ba7c1ac088a5b5a9c67de7d964b59e72851ccc9",
                               "play_test": "f14d72690b19c40bc9da8916976c1c4e85e2c4a65bf3b75d794ca0568043a5ad",
                               "rbx_query": "76acce23aec696278123742a4623c7c085db7d5b54c4e1f60e6f4f17f439f34f",
                               "studioworkflow-tc": "ebd546a15bcfa34657265824803cc42654ff2f6675da0b30e3445a8f6d462e32",
                           })
WINDOWS_184 = Manifest("1.8.4", "windows-x64",
                       "0785f939f1fdc6eb3652c64e9357d752d754cd67afb816d4c7887e8cc2e684f3", {
                           "luau_check.exe": "b5cda95d028d1c70e734d444f8e62dd1762fc3c8231ff5a5435d72c657ebd317",
                           "play_test.exe": "703738ce93b75f64ad0d1f2160ed8958394e1bdd2c0b7452abca5bc6d3b5453a",
                           "rbx_query.exe": "a4498b29f8566871b7ad4e81de85872584f9db4f2e4b055ba48f30254e0b1922",
                           "studioworkflow-tc.exe": "39a90d44a051d81477ea73260fcec478d06d7253aee9d7e452c8aaf53dfe3975",
                       })
LINUX_184 = Manifest("1.8.4", "linux-x64",
                     "61531c0eaa65415c4518a66b71876a61475575c294d08cbdcc8c4fcecc5af50b", {
                         "luau_check": "c3f7e13f98c5e44d8e609f9b22ce9d65ea86c98c3c0d2837d1e4997f56069d76",
                         "play_test": "d21b22a7c81c645f6f2849fdeaa73b825454a1c16ee378542be26265e9229bb5",
                         "rbx_query": "9872476e7f48f48c348736b2f117bc961e0826bbf46c202c271680057982f3bd",
                         "studioworkflow-tc": "3e3db8142d069df34de4380fca8e1a86afb321896108061ce9d0a9be675c4c53",
                     })
MACOS_ARM64_184 = Manifest("1.8.4", "macos-arm64",
                           "ee9a1ec4f957e3285c75dfd5758635834003258e501014542b96040da5ddd7ca", {
                               "luau_check": "602897247dd5086c05c9678db7ad0345cc1c154893353e1125b50d9c5765b587",
                               "play_test": "35d3de93fec6097097a4c94368e7f22213ab0b6a9e49f3055e14804557e8e2cc",
                               "rbx_query": "325cb78aafb1833de2f7fe238206f281fa603ae345b1f07d41ef4a4d6fbdd3df",
                               "studioworkflow-tc": "bfe3eea92b2ff81434240e52a2bd6267fca8665db306d665a14dee9e10d9fbe0",
                           })
WINDOWS_185 = Manifest("1.8.5", "windows-x64",
                       "e665da948ac78439b319e3ecb0a557b1c804f8b4b9416bf7b84c769f023c7743", {
                           "luau_check.exe": "c525a7c712f228bf0495e0f9d4ee730b4a5cb6d7bc1694146e58bac4fd51f716",
                           "play_test.exe": "439cd5eab884fd281570146a28ba0b9fece53f8e1b5be5a82e97f9ffac05760e",
                           "rbx_query.exe": "07547f5aa2ec92ec35cd4ef0f0c86e978422257bd90085f5b476969b0d89ef48",
                           "studioworkflow-tc.exe": "d25aa313ae8fa6f2793696b1164e556b87a6d6d28b020dccef78b1880f8834ad",
                       })
LINUX_185 = Manifest("1.8.5", "linux-x64",
                     "402a8b7aae5424f4c3d4c3642f3253d4d7292a6e45abcf5f3640a6dfcc5215ed", {
                         "luau_check": "17cb3051fc704c5557105c6d58ea1a539db1812f5b7dc4fffdbe8a706cb7cd95",
                         "play_test": "c1b0a054db040552beeb6fb6d6f4f3dabb852b2eeb5e6b9230438ed15aad116f",
                         "rbx_query": "3818d2bf016c722085186d10408fb920ce224a6825a880b42b94f23198a6ab23",
                         "studioworkflow-tc": "583d795cf9956ec705c801369da863ef9e56862549b59a2bbe62133a8a47ed83",
                     })
MACOS_ARM64_185 = Manifest("1.8.5", "macos-arm64",
                           "b93d6d91ca5d6f7671336d9de263f077ed09c4a1c56e288665445953fbd4ed49", {
                               "luau_check": "9896217d62be2fa5ea62fb0c0aa5e697750f2a9ecc66e951e355ec9632d164c7",
                               "play_test": "ef7c7260e153525c51ed1fddfaffb4074b495354c289213f37ba5fae8b117d5a",
                               "rbx_query": "1128efe5feb18fe9c06553a180f054c78ba51e0600b2591b1964db70054cf82b",
                               "studioworkflow-tc": "de2e185f3e933595a19674329d31b8cdaf6172b26d30b81a8e46ddfc3589f865",
                           })
WINDOWS_186 = Manifest("1.8.6", "windows-x64",
                       "0bedd016ba30b5cc3f27e932a9bf4cbed593437b1ffbb6e68e0f7bc8d9658374", {
                           "luau_check.exe": "ac957b8e8f30e7b4bafd7a1f63abe33a604fd649849daa2edc6edcbc317590ac",
                           "play_test.exe": "95565d3e546309d8b8689378ea95c8aecb57fa0f8c3c4a29ff8aa618aa827955",
                           "rbx_query.exe": "3d4ff6e62215c76efe50f5255c9ad28ee55deb6d4351ddfc6a3cd270b03e485c",
                           "studioworkflow-tc.exe": "9172747adde0276188a793aea63781e01cd24f9cf657476b2c91720697052527",
                       })
LINUX_186 = Manifest("1.8.6", "linux-x64",
                     "abd085db65632b36a976668b5220dfcc0ad7c45990edfd1913f7511dc7fb9b8f", {
                         "luau_check": "500c8f27fc0105901c55813f1b36486f4d20a8cc54cff34b3f906dfd7dcc00c6",
                         "play_test": "2a97ee8d2802cf124cac52f61ecd1840d135ad7e068001d6b9ccc3e3905bb317",
                         "rbx_query": "7fb63f644af8228722e99572264889c83ef224b77e61e8d2a3b787e3e007247d",
                         "studioworkflow-tc": "a918991772bad18fdc47fa62ab86677f1551d39b7632a2ad2a09425f817a6bb5",
                     })
MACOS_ARM64_186 = Manifest("1.8.6", "macos-arm64",
                           "7cfdffb47e6168a4f457f69ab5c7670d153065b15628c6d4f9d7a804e6d6d779", {
                               "luau_check": "92650727b743fd4af0819fd7c8d93d3af641cd5a5e9c6a848a85b3053d8123bb",
                               "play_test": "7201349c7ee9605195eeb2dd739421621d9747a0bfe556999f3433170d0f7510",
                               "rbx_query": "3f64a397691ef670f0607458afe68cf861e3b612f9bf22d15b41466c33ad4dd5",
                               "studioworkflow-tc": "980211b45a7c17be7414af1dff26330e9b9a373e840d08fe5781ef86ab436251",
                           })
WINDOWS_187 = Manifest("1.8.7", "windows-x64",
                       "b83a263716dfdee6cdf239ea3ccd7638cb159864c1b1f9accb471d784165c518", {
                           "luau_check.exe": "0b648f8999ae87aabc43ce2d4d2b9f986e18432363031c36a7fd00043f6641e5",
                           "play_test.exe": "7755cd0248aa46359bf941fd1a76902a12d8350d77d2657b1a69ac474d8e4e52",
                           "rbx_query.exe": "8fe502f7968e0668368a1ffcd99d0c432391c478a570a3635cd57316b200f405",
                           "studioworkflow-tc.exe": "3718aaa19d6fbab8f2602b1055f61e8bb21e5f6b5c2b7d43dd3138d7ce4a56d6",
                       })
LINUX_187 = Manifest("1.8.7", "linux-x64",
                     "3a0cef28ea1d03279f7e37354d4f0d1d841bbe80f8b80605e95c5f756935625d", {
                         "luau_check": "d953a5b5d725873797d40ad07e63e1b926b0c96469008c57cbe21fcc9abd4ef5",
                         "play_test": "b71791e56525a6af9c49f107bbad2b80c4c72dff735ca4c5cddbd4801df6963f",
                         "rbx_query": "75915edda4a28757ed7e221fcfc195666dd2b9edc00c6520f12679bf1fd441ae",
                         "studioworkflow-tc": "78d9781804200e410b9b9f0945f3cf83af9793a6a120d5d7be06d415eb144999",
                     })
MACOS_ARM64_187 = Manifest("1.8.7", "macos-arm64",
                           "ec762fc5d3b56900ce349e3c99ee40eb3778425fa7a541864ddbad60c99d7f6e", {
                               "luau_check": "7e1348f25a95550c03b0cb739e53bed6e53470fc6c8dfbe49c581898837a59e0",
                               "play_test": "cd650c9effc766a8da75ca08e70702dd2811c5580e5f3c4f8f69b51d9909aedf",
                               "rbx_query": "9e7c27ad53bac05b8c29b15adc3282a4cfb7970f7018ff0bca0375bae812c585",
                               "studioworkflow-tc": "c49deef95f840f5e66caccfbe54272e7fb942b5eb5280f0c9395351cf1d98562",
                           })
WINDOWS_188 = Manifest("1.8.8", "windows-x64",
                       "b1eec5a01ece42066dd5480125bdaacd4d188c2b75e076a4aa98d41eac17ab85", {
                           "luau_check.exe": "e9d3152789ca2ee8e505d2371e57333edb4f34ba19d3cd77833adb1572ed61d5",
                           "play_test.exe": "688aa639b879c943ef46954c31dfb52a51b3badac9eb52e0fba90c6b80175f20",
                           "rbx_query.exe": "a44864f3c077442629d1179a9a411a24e208071dc7408f63a8e6f14f5f7bdbca",
                           "studioworkflow-tc.exe": "e46117d89c023a4f25d0425d74540655c7634dee5b0fa578f7ebb1669774095f",
                       })
LINUX_188 = Manifest("1.8.8", "linux-x64",
                     "bfb0e29b92ab1dfd0aa00f81c290227e4cb0098d18d4cddb67427700a97e1932", {
                         "luau_check": "f6679e7e9f73ce799eae68b91bd8757fe4e74deda8b17201a563a96578cfdcd5",
                         "play_test": "ae623d79ffea67c8b5aeaee44fbf21886390707ea688e2a09e7a8de7052d85bd",
                         "rbx_query": "a1c16d9d72bbbd5fcfc13316d9cfd3f2b1b5682debaa96025dfb379890fe8528",
                         "studioworkflow-tc": "474112adb1f6e7106bfa95111232daaef9cc16bb2d06c3ebc975182074a7401c",
                     })
MACOS_ARM64_188 = Manifest("1.8.8", "macos-arm64",
                           "0db0b48b2038e456c14b4920f4a27b4fa3224fb3d3ce8027b4426958f5b19c2a", {
                               "luau_check": "a90657f926e10793ea8a1f18d1be58cd001be6824cc0556b6b9b93e49f88f048",
                               "play_test": "0a96eb33f3d287d06d8477db15e6f9efddba643d3da2eb21b3f53b7576c2ad6f",
                               "rbx_query": "9ed265366e0918c16b9bae251b092ccc77b9dad06a6ae90c02c3135a8db0b516",
                               "studioworkflow-tc": "f3afeaef234a8f8a64ffe75253c49f3fe39f441a2f7189f6f78e3aebddcf2e68",
                           })
# tests/package.py adds the manifests of a new version here after its final build. Until then its Windows setup stops.
_WINDOWS = (WINDOWS_110, WINDOWS_120, WINDOWS_130, WINDOWS_140, WINDOWS_150, WINDOWS_160, WINDOWS_161,
            WINDOWS_170, WINDOWS_171, WINDOWS_172, WINDOWS_180, WINDOWS_181, WINDOWS_182, WINDOWS_183,
            WINDOWS_184, WINDOWS_185, WINDOWS_186, WINDOWS_187, WINDOWS_188)
_PORTABLE = (LINUX_181, MACOS_ARM64_181, LINUX_182, MACOS_ARM64_182, LINUX_183, MACOS_ARM64_183, LINUX_184,
             MACOS_ARM64_184, LINUX_185, MACOS_ARM64_185, LINUX_186, MACOS_ARM64_186, LINUX_187,
             MACOS_ARM64_187, LINUX_188, MACOS_ARM64_188)
RELEASES = {(release.version, release.target): release for release in (*_WINDOWS, *_PORTABLE)}


@lru_cache(maxsize=1)
def _machine():
    if os.name == "nt":  # platform.machine() asks WMI: 60 ms, and seconds while that service is busy
        import ctypes
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        process, native = ctypes.c_ushort(), ctypes.c_ushort()
        with contextlib.suppress(AttributeError):  # Windows before 10
            kernel.IsWow64Process2.argtypes = ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
            if kernel.IsWow64Process2(kernel.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)):
                known = {0x8664: "amd64", 0xAA64: "arm64"}.get(native.value)
                if known:
                    return known
    import platform
    return platform.machine().lower()


def host_target():
    machine = _machine()
    if sys.platform == "win32" and machine in ("amd64", "x86_64"):
        return "windows-x64"
    if sys.platform == "darwin":
        if machine in ("arm64", "aarch64"):
            return "macos-arm64"
        if machine == "x86_64":
            return "macos-x64"
    # The Linux executables need glibc. A musl system such as Alpine has none.
    if sys.platform == "linux" and machine in ("x86_64", "amd64"):
        import platform
        if platform.libc_ver()[0] == "glibc":
            return "linux-x64"
    return None


def _digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate manifest key")
    return result


def _read_json(path, pin=None):
    with path.open("rb") as source:
        data = source.read(8193)
    if len(data) > 8192:
        raise ValueError("Manifest exceeds 8 KiB")
    if pin is not None and hashlib.sha256(data).hexdigest() != pin:
        raise ValueError("Local manifest SHA-256 mismatch")
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique)


def _check_files(files, names):
    if not isinstance(files, dict) or set(files) != set(names) or not all(map(_digest, files.values())):
        raise ValueError("Expected SHA-256 checksums for exactly the four native tools, plus sw_core where it ships")


def _requires_pins(version):
    """Windows releases from 1.6.0 on. A development version that is not three numbers only warns."""
    numbers = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version)
    return numbers is not None and tuple(map(int, numbers.groups())) >= (1, 6, 0)


for _release in _WINDOWS:
    if _requires_pins(_release.version):
        _check_files(_release.files, _release.names)


def _check_release(release, target, *, published):
    if release.version != __version__ or release.target != target or not _digest(release.sha256):
        raise ValueError(f"Expected version {__version__}, target {target} and a ZIP SHA-256")
    # Legacy archive-only registrations derive their hashes on verified extraction.
    if not published or release.files is not None:
        _check_files(release.files, release.names)
    if target == "windows-x64" and _requires_pins(release.version):
        for old in _WINDOWS:
            if old.version == release.version:
                continue
            if release.sha256 == old.sha256:
                raise ValueError(f"Cannot reuse the {old.version} ZIP as {release.version}")
            if not old.files or not release.files:
                continue
            names = release.names if old is WINDOWS_160 else ("play_test.exe", "studioworkflow-tc.exe")
            for name in names:
                if release.files[name] in old.files.values():
                    raise ValueError(f"Cannot reuse {name} from {old.version} as {release.version}")


def selected(target):
    path, pin = os.environ.get(MANIFEST_ENV), os.environ.get(PIN_ENV)
    if not path and not pin:
        release = RELEASES.get((__version__, target)) if target else None
        if release is not None:
            _check_release(release, target, published=True)
        return release
    if sys.prefix == sys.base_prefix:
        raise ValueError("Run with the Python interpreter in the setup virtual environment "
                         f"or unset both {MANIFEST_ENV} and {PIN_ENV}")
    if not target or not path or not Path(path).is_absolute() or not _digest(pin):
        raise ValueError(f"Local tools need a supported host, an absolute {MANIFEST_ENV} and a trusted {PIN_ENV}")
    data = _read_json(Path(path), pin)
    if not isinstance(data, dict) or set(data) != {"version", "target", "sha256", "files"}:
        raise ValueError("Invalid local manifest format")
    release = Manifest(**data)
    _check_release(release, target, published=False)
    return release


def directory(release):
    return Path(sys.prefix) / "studioworkflow-bin" / release.target / release.sha256


def _stat(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Unexpected link in native tools: {path}")
    return info


def _present(folder):
    try:
        for path in (folder.parent.parent, folder.parent, folder):
            if not stat.S_ISDIR(_stat(path).st_mode):
                raise ValueError(f"Expected a directory: {path}")
    except FileNotFoundError:
        return False
    return True


def _file_hash(path):
    # In large pieces: next to a busy thread, each piece waits for its turn on the interpreter twice.
    digest, piece = hashlib.sha256(), memoryview(bytearray(READ_BYTES))
    with path.open("rb", buffering=0) as source:
        while size := source.readinto(piece):
            digest.update(piece[:size])
    return digest.hexdigest()


@lru_cache(maxsize=8)
def _probe_hash(path, fingerprint):
    # Status checks can probe the same observer once per place. Launches always rehash.
    return _file_hash(path)


def probe_hash(path, info):
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MEMBER_LIMIT:
        raise ValueError("Invalid file for checksum probe")
    fingerprint = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    with _PROBING:  # a second caller waits for the answer instead of reading the same file
        return _probe_hash(path, fingerprint)


def probe_installed():
    """Reads ahead what the first status shows: the observer and play_test have 80 MB together."""
    for name in ("studioworkflow-tc", "play_test"):
        with contextlib.suppress(RuntimeError):  # status reports it
            installed(f"{name}.exe" if os.name == "nt" else name)


def _verify(folder, release, names, *, fresh=True, verified=None):
    files = release.files
    if files is None:
        receipt = folder / "checksums.json"
        if not stat.S_ISREG(_stat(receipt).st_mode):
            raise ValueError("Invalid checksum receipt")
        files = _read_json(receipt)
        _check_release(replace(release, files=files), release.target, published=False)
    _check_files(files, release.names)
    for name in names:
        path = folder / name
        info = _stat(path)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MEMBER_LIMIT:
            raise ValueError(f"Invalid installed file: {name}")
        if release.target != "windows-x64" and not os.access(path, os.X_OK):
            raise ValueError(f"Tool lacks execute permission: {path}")
        actual = _file_hash(path) if fresh else probe_hash(path, info)
        if actual != files[name]:
            raise ValueError(f"Installed SHA-256 mismatch for {name}")
        if fresh and verified is not None:
            verified[path] = actual


def installed(filename, *, fresh=False, verified=None):
    """Optionally report the fresh SHA-256 by path for this lookup. Probes never qualify."""
    try:
        # Still validate explicit manifest settings when no venv is available.
        target = host_target() if sys.prefix != sys.base_prefix else None
        release = selected(target)
        if not release:
            return None
        # Older MCP callers probe the observer with the Windows suffix on every platform.
        if filename == "studioworkflow-tc.exe" and release.target != "windows-x64":
            filename = "studioworkflow-tc"
        if filename not in release.names:
            return None
        folder = directory(release)
        if not _present(folder):
            if os.environ.get(MANIFEST_ENV):
                raise ValueError(f"Local tools have not been installed in {folder}")
            return None
        if os.path.lexists(folder / REFUSED):
            return None
        if verified is None:
            _verify(folder, release, [filename], fresh=fresh)
        else:
            _verify(folder, release, [filename], fresh=fresh, verified=verified)
        return folder / filename
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Cannot verify {filename}: {error}. See docs/prebuilt.md for recovery.") from error


def _check_header(path, target):
    with path.open("rb") as source:
        header = source.read(64)
        if target == "windows-x64":
            if len(header) == 64 and header[:2] == b"MZ":
                source.seek(int.from_bytes(header[60:64], "little"))
                pe = source.read(26)
                if (len(pe) == 26 and pe[:6] == b"PE\0\0\x64\x86" and pe[24:26] == b"\x0b\x02"
                        and int.from_bytes(pe[22:24], "little") & 0x2002 == 2):
                    return
        elif target == "linux-x64":
            # 64-bit little-endian ELF, an executable or position-independent one, for x86-64.
            if (len(header) == 64 and header[:6] == b"\x7fELF\x02\x01"
                    and header[16:18] in (b"\x02\0", b"\x03\0") and header[18:20] == b"\x3e\0"):
                return
        else:
            cpu = {"macos-arm64": 0x0100000C, "macos-x64": 0x01000007}[target]
            if (len(header) >= 32 and header[:4] == b"\xcf\xfa\xed\xfe"
                    and int.from_bytes(header[4:8], "little") == cpu and int.from_bytes(header[12:16], "little") == 2):
                return
    raise ValueError(f"{path.name} is not a {target} executable")


def _check_download_time(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError(f"Native tools download exceeded {DOWNLOAD_SECONDS} seconds. "
                           f"Retry or provide the matching local ZIP via {ZIP_ENV}.")


def _copy(source, dest, limit, *, deadline=None):
    digest = hashlib.sha256()
    read = getattr(source, "read1", None) if deadline is not None else None
    if not callable(read):
        read = source.read
    while True:
        _check_download_time(deadline)
        chunk = read(1024 * 1024)
        _check_download_time(deadline)
        if not chunk:
            break
        limit -= len(chunk)
        if limit < 0:
            raise ValueError("Native tools exceed the size limit")
        digest.update(chunk)
        dest.write(chunk)
    return digest.hexdigest()


def _extract(bundle, release, staging):
    import zipfile
    members = bundle.infolist()
    if len(members) > 256 or sum(item.file_size for item in members) > TOTAL_LIMIT:
        raise ValueError("Too many ZIP entries or excessive uncompressed size")
    hashes = {}
    for name in release.names:
        matches = [item for item in members if item.filename.casefold() == name.casefold()]
        if len(matches) != 1 or matches[0].orig_filename != name:
            raise ValueError(f"Expected exactly one ZIP entry named {name}")
        item = matches[0]
        if (not 0 < item.file_size <= MEMBER_LIMIT or item.flag_bits & 1
                or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)):
            raise ValueError(f"Invalid ZIP entry for {name}")
        path = staging / name
        with bundle.open(item) as source, path.open("xb") as dest:
            hashes[name] = _copy(source, dest, item.file_size)
            if dest.tell() != item.file_size:
                raise ValueError(f"Truncated ZIP entry for {name}")
        if release.files is not None and hashes[name] != release.files[name]:
            raise ValueError(f"SHA-256 mismatch for {name}")
        _check_header(path, release.target)
        if release.target != "windows-x64":
            path.chmod(0o755)
            if not os.access(path, os.X_OK):
                raise ValueError(f"Cannot execute tools under {staging.parent}")
    if release.files is None or release.sha256 == WINDOWS_110.sha256:
        _check_release(replace(release, files=hashes), release.target, published=False)
        (staging / "checksums.json").write_text(json.dumps(hashes), encoding="utf-8")
    return hashes


def _publish(staging, folder):
    """Rename the verified tools into place. On Windows an antivirus can hold new executables for a few seconds."""
    for delay in (0.1, 0.3, 1, 3):
        try:
            staging.rename(folder)
            return
        except PermissionError:
            time.sleep(delay)
    try:
        staging.rename(folder)
    except PermissionError as error:
        raise ValueError(f"Cannot create {folder}: the new files are in use or blocked ({error.strerror}). "
                         "Nothing was installed or replaced. Check the antivirus and retry.") from error


def install(release, archive=None):
    if sys.prefix == sys.base_prefix:
        raise ValueError("Run with the Python interpreter in the setup virtual environment.")
    published = release is RELEASES.get((__version__, release.target))
    _check_release(release, host_target(), published=published)
    folder = directory(release)
    if _present(folder):
        try:
            _verify(folder, release, release.names)
        except (OSError, ValueError) as error:
            raise ValueError(f"{error}. Close the tools and move {folder} aside before retrying.") from error
        if archive is None:
            return folder
    if archive is None and not published:
        raise ValueError(f"Local manifest requires a local ZIP argument or {ZIP_ENV}")
    folder.parent.mkdir(parents=True, exist_ok=True)
    # A file still held by an antivirus must not replace the error below with one about removing the staging copy.
    with tempfile.TemporaryDirectory(dir=folder.parent, ignore_cleanup_errors=True) as tmp:
        staging = Path(tmp) / "bin"
        staging.mkdir()
        with tempfile.TemporaryFile(dir=tmp) as data:
            if archive is None:
                import urllib.request
                from .packages import tls_context
                deadline = time.monotonic() + DOWNLOAD_SECONDS
                with urllib.request.urlopen(release.url, timeout=60, context=tls_context()) as source:
                    digest = _copy(source, data, LIMIT, deadline=deadline)
                _check_download_time(deadline)
            else:
                with archive.open("rb") as source:
                    digest = _copy(source, data, LIMIT)
            if digest != release.sha256:
                raise ValueError(f"SHA-256 mismatch for {release.asset}. No tools installed.")
            import zipfile
            with zipfile.ZipFile(data) as bundle:
                hashes = _extract(bundle, release, staging)
        if not _present(folder):
            _publish(staging, folder)
        else:
            _verify(folder, replace(release, files=hashes), release.names)
    return folder


def refusal(folder, release):
    """Why this system does not start one of the tools, or None. Each only answers that it got no request."""
    for name in release.names:
        try:
            answer = subprocess.run([str(folder / name), "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                                    timeout=60)
        except (OSError, subprocess.TimeoutExpired) as error:
            return f"{name}: {error}"
        # A loader that misses a library or a symbol ends the program with a signal, or with 1 where glibc is too old.
        if answer.returncode not in (0, 1, 2) or b"GLIBC_" in answer.stderr:
            lines = answer.stderr.decode("utf-8", "replace").strip().splitlines()
            return f"{name}: {lines[0][:300] if lines else f'exit code {answer.returncode}'}"
    return None


def translated():
    """An Intel Python on Apple Silicon."""
    answer = subprocess.run(["/usr/sbin/sysctl", "-n", "sysctl.proc_translated"], stdin=subprocess.DEVNULL,
                            capture_output=True)
    return answer.stdout.strip() == b"1"


def configured_archive():
    value = os.environ.get(ZIP_ENV)
    if not value:
        return None
    archive = Path(value)
    if not archive.is_absolute():
        raise ValueError(f"{ZIP_ENV} must be an absolute path")
    return archive


def main(argv=None):
    import argparse
    import http.client
    import zipfile
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", nargs="?", type=Path, help="local ZIP matching the selected manifest")
    args = parser.parse_args(argv)
    target = host_target()
    try:
        archive = args.archive or configured_archive()
        release = selected(target)
        if not release:
            reason = f"No pinned tools for {target or sys.platform} in StudioWorkflow {__version__}."
            if archive or (target == "windows-x64" and _requires_pins(__version__)):
                raise ValueError(reason + " See docs/prebuilt.md for local verification.")
            guide = "docs/mac.md" if sys.platform == "darwin" else "docs/prebuilt.md"
            print(f"{reason} Skipping native tools. Editing, sync and Studio control work without them. Headless Play, "
                  f"syntax checks and place file queries need a local build: see {guide}.", file=sys.stderr)
            return
        folder = install(release, archive)
        if target != "windows-x64":
            (folder / REFUSED).unlink(missing_ok=True)
            why = refusal(folder, release)
            if why:
                (folder / REFUSED).write_text(why + "\n", encoding="utf-8")
                print(f"This computer does not start the {target} tools ({why}). Setup goes on without them: editing, "
                      "sync and Studio control work, and headless Play, syntax checks and place file queries do not. "
                      "Please report it at https://github.com/TrapstarKS/StudioWorkflow/issues.", file=sys.stderr)
                return
    except (OSError, http.client.HTTPException, ValueError, zipfile.BadZipFile, zlib.error) as error:
        parser.exit(1, f"Native tools: {error}\nSet STUDIOWORKFLOW_SKIP_BINARIES=1 for plugin-only setup.\n")
    label = "Windows" if target == "windows-x64" else target
    print(f"{label} tools ready in {folder}", file=sys.stderr)
    if target in UNPROVEN:
        print("They are experimental: built on another system and not confirmed on a Mac yet.", file=sys.stderr)
    if target == "macos-x64" and translated():
        print("This Python is the Intel one on an Apple Silicon Mac. An arm64 Python gets faster tools.", file=sys.stderr)


if __name__ == "__main__":
    main()
