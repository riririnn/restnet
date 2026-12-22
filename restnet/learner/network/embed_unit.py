import torch
import torch.nn as nn
import torch.nn.functional as F


class EmbedNet(nn.Module):
    def __init__(self, num_input_channels, num_hidden_channels, kernel_size):
        super(EmbedNet, self).__init__()
        padding = kernel_size // 2
        self.conv = nn.Conv2d(
            num_input_channels,
            num_hidden_channels,
            kernel_size=kernel_size,
            stride=1,
            padding=padding,
            bias=False,
        )
        self.bn = nn.BatchNorm2d(num_hidden_channels)

    def forward(self, x):
        x = self.conv(x)
        x = self.bn(x)
        x = F.relu(x)
        return x


class HandEmbed(nn.Module):
    """One token for each owner and kind of piece in hand (9x9 shogi only), looked up by
    the number held, 0 to 8 or more."""

    def __init__(self, num_hidden_channels):
        super(HandEmbed, self).__init__()
        self.table = nn.Embedding(14 * 9, num_hidden_channels)
        self.register_buffer("first", torch.arange(14) * 9)

    def forward(self, state):
        # planes 31-44 of getFeatures (shogi.cpp): the number in hand on every square
        count = state[:, 31:45, 0, 0].clamp(max=8).long()
        return self.table(self.first + count)
