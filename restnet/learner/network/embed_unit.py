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


class PieceEmbed(nn.Module):
    """The places of the 40 pieces (9x9 shogi only): the 81 squares, then 76 places in
    hand, one for each piece of a kind that a player can hold."""

    def __init__(self, num_hidden_channels):
        super(PieceEmbed, self).__init__()
        most = [18, 4, 4, 4, 2, 2, 4] * 2  # P L N S B R G, own and then enemy
        self.table = nn.Embedding(14, num_hidden_channels)
        self.register_buffer("kind", torch.tensor([k for k in range(14) for _ in range(most[k])]))
        self.register_buffer("nth", torch.tensor([i for m in most for i in range(m)]))

    def forward(self, state):
        # planes 0-27 of getFeatures (shogi.cpp): the pieces; 31-44: the number in hand
        on_board = state[:, :28].sum(1).flatten(1) > 0
        in_hand = state[:, 31:45, 0, 0][:, self.kind] > self.nth
        where = torch.cat([on_board, in_hand], dim=1).float().topk(40, dim=1).indices
        hand = self.table(self.kind).unsqueeze(0).expand(state.shape[0], -1, -1)
        return hand, where
