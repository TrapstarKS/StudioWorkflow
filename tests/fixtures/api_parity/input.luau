local Players = game:GetService("Players")
local screen = Instance.new("ScreenGui")
screen.Name = "ParityScreen"
screen.IgnoreGuiInset = true
screen.Parent = Players.LocalPlayer:WaitForChild("PlayerGui", 2)

local function button(name, layer)
    local control = Instance.new("TextButton")
    control.Name = name
    control.Position = UDim2.fromOffset(80, 80)
    control.Size = UDim2.fromOffset(120, 100)
    control.ZIndex = layer
    control.Text = name
    control.Active = true
    control.Parent = screen
    screen:SetAttribute(name, 0)
    control.Activated:Connect(function()
        screen:SetAttribute(name, screen:GetAttribute(name) + 1)
    end)
end

button("Back", 1)
button("Front", 2)
task.wait()
